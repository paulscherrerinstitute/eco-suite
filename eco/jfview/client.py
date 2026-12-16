"""eco's side of jfview: starts the frame process, feeds it the
diffractometer, and brings ROI results back into eco (scan counter).

``JFView`` (made by ``jf.live.viewer()``):

- starts ``eco/jfview/server.py`` as a subprocess (or a thread with
  ``inprocess=True``) on the stream of ``jf.live``, with its geometry and
  ROIs; by default it takes 10 consecutive frames every second from the DAQ
  node, not the full stream (``block=``/``block_interval=``, ``set_block()``);
- a feeder thread reads the crystal's diffractometer angles, energy and UB
  (``rob.recspace.si``; or ``angles=``/``energy=``/``ub=`` callables) and any
  watched parameters (``watch(delay=las.delay)``), computes hklforge's
  detector and sample matrices for them and posts each new position: the
  page builds its reciprocal-space views from these, the server keeps ROI
  means per position (``history()``);
- ROIs and the detector geometry edited in the page come back to
  ``jf.live`` (and the other way around);
- ``counter()`` is a scan counter: per step it takes N frames from the
  process and returns the ROI sums (all, laser on, off, on-off);
- DAP: the page's "ROIs -> DAP" and "show DAP ROIs" are carried out here,
  in the eco session (the frame process never talks to DAP): writes go
  through ``jf.live.rois_to_dap()`` (``JungfrauLive.allow_dap_write = False``
  turns them off); DAP's ROIs are read at most every
  10 s and only while a page shows them.

The feeder only reads: nothing here moves anything, and nothing is written
to DAP unless a page asks (after its confirmation dialog).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent


def position_message(angles: dict, energy, ub=None, params=None, crystal=None):
    """What the page needs for one diffractometer position, from hklforge."""
    from eco.utilities import recspace_calc as rc
    from hklforge.geometry import wavevector

    G = rc.GEOMETRY
    a = {n: 0.0 for n in rc.POSITION_ORDER}
    a.update({k: float(v) for k, v in (angles or {}).items() if k in a})
    msg = {
        "angles": a,
        "energy": float(energy),
        "k": float(wavevector(energy)),
        "D": np.asarray(G.detector_matrix(a)).tolist(),
        "S": np.asarray(G.sample_matrix(a)).tolist(),
        "beam": [float(x) for x in G.beam],
        "up": np.asarray(G.up_direction(), float).tolist(),
        "params": {k: float(v) if isinstance(v, (int, float, np.floating)) else v for k, v in (params or {}).items()},
        "crystal": crystal,
    }
    if ub is not None:
        ub = np.asarray(ub, float)
        msg["UB"] = ub.tolist()
    return msg


class _Http:
    def __init__(self, url):
        self.url = url.rstrip("/")

    def get(self, path, timeout=5):
        with urllib.request.urlopen(self.url + path, timeout=timeout) as r:
            return json.loads(r.read())

    def get_raw(self, path, timeout=10):
        with urllib.request.urlopen(self.url + path, timeout=timeout) as r:
            return r.read(), dict(r.headers)

    def post(self, path, obj, timeout=5):
        req = urllib.request.Request(self.url + path, json.dumps(obj).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())


class JFView:
    """The viewer of one ``JungfrauLive``; see the module docstring."""

    def __init__(self, live, crystal=None, angles=None, energy=None, ub=None, address=None,
                 host="127.0.0.1", port=0, bin=None, laser_key=None, interval=0.5, inprocess=False,
                 title=None, planes=None, block=None, block_interval=None):
        self.live = live
        self.crystal = crystal
        self._angles_src, self._energy_src, self._ub_src = angles, energy, ub
        self.address = address
        self.host, self.port, self.bin = host, port, bin
        self.laser_key = laser_key
        self.interval = interval
        self.inprocess = inprocess
        self.title = title or f"jfview {live._name() if live is not None else ''}".strip()
        self.planes = planes  # default planes of the page: [[u, v, w, name, c], ...]
        # stream use (see JFStreamReceiver): default from jf.live, else 10 frames every 1 s
        self.block = block if block is not None else getattr(live, "block", 10)
        self.block_interval = (block_interval if block_interval is not None
                               else getattr(live, "interval", 1.0))
        self.watched = {}
        self.proc = None
        self.server = None
        self.http = None
        self._stop = threading.Event()
        self._config_version = None
        self.last_error = None
        # DAP: what the page asked last, and what we tell it
        self.dap_read_period = 10.0
        self._dap = {}              # rois, read_time, read_error, write
        self._dap_done = 0          # id of the last write request handled
        self._dap_read_t = 0.0
        self._daq_read_t = 0.0
        self._dap_busy = threading.Lock()

    # lifecycle
    def start(self, open_browser=True):
        address = self.address or (self.live.resolve() if self.live is not None else None)
        cfg = {"title": self.title}
        if self.live is not None:
            cfg["geometry"] = self.live.geometry.to_dict()
            cfg["rois"] = {n: r.spec() for n, r in self.live.rois.items()}
        if self.laser_key:
            cfg["laser_key"] = self.laser_key
        if self.planes:
            cfg["planes"] = self.planes
        if self.inprocess:
            from .server import JFViewServer

            self.server = JFViewServer(address, self.host, self.port, self.bin, cfg.get("geometry"),
                                       cfg.get("rois"), title=self.title, block=self.block,
                                       interval=self.block_interval).start()
            if self.laser_key or self.planes:
                self.server.set_config({"laser_key": self.laser_key, "planes": self.planes})
            port = self.server.port
        else:
            cmd = [sys.executable, str(HERE / "server.py"), "--host", self.host, "--port", str(self.port),
                   "--config", json.dumps(cfg), "--parent-pid", str(os.getpid()),
                   "--block", str(int(self.block)), "--interval", str(float(self.block_interval))]
            if address:
                cmd += ["--address", address]
            if self.bin:
                cmd += ["--bin", str(self.bin)]
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=None, text=True)
            port = self._wait_port()
        host = "127.0.0.1" if self.host in ("0.0.0.0", "") else self.host
        self.http = _Http(f"http://{host}:{port}")
        threading.Thread(target=self._feed, name="jfview-feeder", daemon=True).start()
        if open_browser:
            self.open()
        return self

    def _wait_port(self, timeout=30):
        t0 = time.time()
        while time.time() - t0 < timeout:
            line = self.proc.stdout.readline()
            if not line:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"jfview process ended (code {self.proc.returncode})")
                continue
            if line.startswith("JFVIEW_PORT"):
                threading.Thread(target=self._drain, daemon=True).start()
                return int(line.split()[1])
        raise TimeoutError("jfview process did not report its port")

    def _drain(self):
        for _ in self.proc.stdout:
            pass

    @property
    def url(self):
        return self.http.url + "/" if self.http else None

    def open(self):
        webbrowser.open(self.url)
        print(f"jfview: {self.url}")

    def stop(self):
        self._stop.set()
        try:
            self.http.post("/api/stop", {}, timeout=2)
        except Exception:
            pass
        if self.server is not None:
            self.server.stop()
        if self.proc is not None:
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    # feeding
    def watch(self, **adjustables):
        """Parameters stored with every position and plottable against, e.g.
        ``watch(delay=las.delay, T=thc.lakeshore.temp_A)`` (anything with
        get_current_value(), or a callable)."""
        self.watched.update(adjustables)

    def unwatch(self, *names):
        for n in names:
            self.watched.pop(n, None)

    def _read(self, src):
        """A source: eco Detector/Adjustable, a callable, or a fixed value."""
        if hasattr(src, "get_current_value"):
            return src.get_current_value()
        return src() if callable(src) else src

    def current_position(self):
        c = self.crystal
        angles = (self._read(self._angles_src) if self._angles_src is not None
                  else (c._angles() if c is not None else {}))
        energy = (self._read(self._energy_src) if self._energy_src is not None
                  else (c.get_energy() if c is not None else 9000.0))
        ub = (self._read(self._ub_src) if self._ub_src is not None
              else (c._ub() if c is not None else None))
        params = {}
        for name, src in self.watched.items():
            try:
                params[name] = self._read(src)
            except Exception as e:
                params[name] = None
                self.last_error = e
        return position_message(angles, energy, ub, params, getattr(c, "name", None))

    def _feed(self):
        while not self._stop.is_set():
            try:
                self.http.post("/api/position", self.current_position())
                self._sync_config()
            except Exception as e:
                self.last_error = e
            self._stop.wait(self.interval)

    def _sync_config(self):
        """Report jf.live's ROIs to the viewer (it shows whether they agree)
        and take over the viewer's changes: geometry always, ROIs when the
        page has auto-sync on or asked for it ("-> eco")."""
        if self.live is None:
            return
        live = self.live
        rep = self.http.post("/api/eco", {"rois": {n: r.spec() for n, r in live.rois.items()},
                                          "applied_version": self._config_version, "dap": self._dap_status()})
        self._dap_requests(rep)
        asked = rep.get("request") == "to_eco"
        if self._config_version is None and not asked:  # the viewer was started from jf.live's config
            self._config_version = rep["config_version"]
            return
        changed = self._config_version is not None and rep["config_version"] != self._config_version
        take_rois = asked or (changed and rep.get("auto", True))
        if not (changed or take_rois):
            return
        self._config_version = rep["config_version"]
        if changed:
            g = rep["geometry"]
            live.set_geometry(g["distance"], g["center"], g["pixel_size"], g["fast_axis"], g["slow_axis"])
        if take_rois:
            from_spec = _live_module().roi_from_spec
            live.rois = {n: from_spec(n, r) for n, r in rep["rois"].items()}
            live.save()

    # DAP (see the module docstring)
    def _dap_status(self):
        jf = getattr(self.live, "_jf", None)
        return {"allowed": bool(getattr(self.live, "allow_dap_write", True)), "available": jf is not None,
                "detector": getattr(jf, "jf_id", None), **self._dap}

    def _dap_requests(self, rep):
        """Write / read DAP when the page asks, in a thread of its own: the
        broker can be slow, the position feed must not wait for it."""
        req = rep.get("dap_request")
        write = req is not None and req.get("id", 0) > self._dap_done
        read = rep.get("dap_show") and time.time() - self._dap_read_t > self.dap_read_period
        # the DAQ's storage ROIs: an eco setting, not the broker, so always kept current
        read_daq = time.time() - self._daq_read_t > self.dap_read_period
        if not (write or read or read_daq) or getattr(self.live, "_jf", None) is None or not self._dap_busy.acquire(blocking=False):
            return

        def run():
            try:
                if write:
                    self._dap_done = req["id"]
                    target = req.get("target", "dap")
                    try:
                        rois = dict(zip(req["names"], req["rois"]))
                        if target == "daq":
                            self.live.rois_to_daq(names=list(rois), rois=rois, force=req.get("force", False),
                                                  shape=req.get("shape"))
                            self._daq_read()
                        else:
                            self.live.rois_to_dap(rois=rois)
                        self._dap["write"] = {"id": req["id"], "ok": True, "time": time.time(), "names": req["names"],
                                              "target": target}
                        self._dap_read_t = 0.0  # show what DAP has now
                    except Exception as e:
                        self._dap["write"] = {"id": req["id"], "ok": False, "time": time.time(), "error": str(e),
                                              "target": target}
                if read_daq and not write:
                    self._daq_read()
                if read or (write and rep.get("dap_show")):
                    self._dap_read_t = time.time()
                    try:
                        self._dap.update(rois=self.live.dap_rois(), read_time=time.time(), read_error=None)
                    except Exception as e:
                        self._dap.update(read_error=str(e))
            finally:
                self._dap_busy.release()

        threading.Thread(target=run, daemon=True, name="jfview-dap").start()

    def _daq_read(self):
        """The DAQ's storage ROIs and the settings they depend on, for the page."""
        self._daq_read_t = time.time()
        try:
            self._dap["daq"] = {**self.live.daq_status(), "available": True,
                                "allowed": bool(getattr(self.live, "allow_daq_write", True))}
        except Exception as e:
            self._dap["daq"] = {"available": False, "error": str(e)}

    def set_block(self, block=None, interval=None):
        """Blocks of ``block`` consecutive frames (1, 10, 100, 1000; 0: full
        stream) every ``interval`` s, from the next block on."""
        self.http.post("/api/config", {"block": block, "interval": interval})
        st = self.state()["status"]
        self.block, self.block_interval = st["block"], st["interval"]

    def push_config(self):
        """jf.live's ROIs and geometry -> the page."""
        self.http.post("/api/config", {"geometry": self.live.geometry.to_dict(),
                                       "rois": {n: r.spec() for n, r in self.live.rois.items()}})
        self._config_version = self.http.get("/api/state")["config_version"]

    # results
    def state(self):
        return self.http.get("/api/state")

    def history(self):
        """ROI means per diffractometer position (and watched parameters),
        as a pandas DataFrame."""
        import pandas as pd

        return pd.DataFrame(self.http.get("/api/history")["rows"])

    def pixel_mask(self, name):
        """Boolean map (full-resolution pixel space) of the viewer's ROI
        ``name`` at the current position, as the viewer evaluates it, also
        for ROIs drawn in the angular map (2theta/azimuth, gamma/delta,
        |q|/azimuth). ``jf.live.pixel_mask`` gives the same from eco once
        the ROIs are synced."""
        from urllib.parse import quote

        body, h = self.http.get_raw(f"/api/roi_mask?name={quote(name)}")
        meta = json.loads(h["X-Meta"])
        return np.frombuffer(body, np.uint8).reshape(meta["shape"]).astype(bool)

    def acquire(self, n=10, timeout=30):
        """ROI sums of the next n frames (mean, sem, n; all / on / off / diff)."""
        return self.http.post("/api/acquire", {"n": n, "timeout": timeout}, timeout=timeout + 5)

    def reset(self, what="accumulation"):
        self.http.post("/api/reset", {"what": what})

    def counter(self, name=None, keys=None):
        """A scan counter: ROI values from N frames per step (``Npulses``)."""
        return JFViewCounter(self, name or f"{self.title}_rois", keys)

    def __repr__(self):
        if not self.http:
            return "<JFView (not started)>"
        try:
            st = self.state()["status"]
            mode = "full stream" if not st.get("block") else f"{st['block']} frames / {st['interval']:g} s"
            return (f"<JFView {self.url} {st['state']} {st['address']} ({mode}): {st['received']} frames, "
                    f"{st['rate']:.1f} Hz, processed {st['processed']}, dropped {st['dropped']}>")
        except Exception as e:
            return f"<JFView {self.url} (no answer: {e})>"


def _live_module():
    try:
        from eco.detector import jungfrau_live
    except Exception:  # running without eco importable (demo): the server's copy
        from .server import _load_live

        jungfrau_live = _load_live()
    return jungfrau_live


def _roi_cls():
    return _live_module().Roi


class _Acquisition:
    """What StepScan uses of eco.acquisition.utilities.Acquisition: wait()."""

    def __init__(self, acquire, hold=False, get_result=lambda: None):
        self._get_result = get_result
        self._error = None

        def run():
            try:
                acquire()
            except Exception as e:
                self._error = e

        self._thread = threading.Thread(target=run, daemon=True)
        if not hold:
            self._thread.start()

    def wait(self):
        self._thread.join()
        if self._error:
            raise self._error
        return self._get_result()


class JFViewCounter:
    """Scan counter (eco's duck-typed protocol, see
    eco.acquisition.counter_protocol): per step N frames from the jfview
    process, their ROI sums. Results per step in ``.steps``; ``.values()``
    as a DataFrame."""

    def __init__(self, view, name, keys=None):
        self.view = view
        self.name = name
        self.keys = keys  # e.g. ["peak.all", "peak.diff"]; None: everything
        self.steps = []
        self.callbacks_start_scan = [self._start_scan]
        self.callbacks_start_step = []
        self.callbacks_step_counting = []
        self.callbacks_end_step = []
        self.callbacks_end_scan = []

    def _start_scan(self, *args, **kwargs):
        self.steps = []

    def acquire(self, scan=None, Npulses=10, **kwargs):
        try:
            from eco.acquisition.utilities import Acquisition
        except Exception:  # eco's needs epics; outside the beamline a minimal handle does
            Acquisition = _Acquisition

        result = {}

        def run():
            r = self.view.acquire(int(Npulses or 10), timeout=max(30, 2 * int(Npulses or 10)))
            if self.keys:
                r = {k: r.get(k) for k in self.keys} | {"n": r.get("n")}
            self.steps.append(r)
            result["value"] = r
            return r

        return Acquisition(acquire=run, hold=False, get_result=lambda: result.get("value"))

    def start(self, scan=None, **kwargs):
        return None

    def stop(self, scan=None, **kwargs):
        return {"files": []}

    def values(self):
        import pandas as pd

        return pd.DataFrame(self.steps)

    def __repr__(self):
        return f"<JFViewCounter {self.name}: {len(self.steps)} steps>"
