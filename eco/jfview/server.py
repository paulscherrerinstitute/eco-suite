"""jfview's frame process: receiver, accumulation, ROI integration, HTTP.

Runs as its own process (``python server.py --port 0``, started by
``eco.jfview.client.JFView``), like the camera viewer's frame process: the
decoding, conversion (jungfrau_utils), binning and serving then cost the
eco session nothing. It imports no eco (a cold ``import eco`` is slow on
the consoles): only numpy, pyzmq and ``eco/detector/jungfrau_live.py``,
loaded by file path. ``JFViewServer`` can also run in a thread of the
calling process (tests, ``python scripts/demo_jfview.py --inprocess``).

Everything the page and eco need goes over HTTP on 127.0.0.1 (or ``--host``):

GET  /                     the page
GET  /api/state            JSON: status, position (angles, energy, k, matrices,
                           UB, params), detector geometry, ROIs, counts, versions
GET  /api/frame            binary float32 [4, h, w]: last frame (block mean in
                           block mode), mean, laser
                           on, laser off (binned; NaN = no data); X-Meta header
GET  /api/trace?since=i    per-frame ROI sums since index i
GET  /api/roi_mask?name=   boolean pixel map of one ROI (uint8 0/1, full resolution,
                           current position; shape in the X-Meta header)
GET  /api/history          one record per diffractometer position: params,
                           angles, frames, ROI means (all / on / off)
POST /api/position         {angles, energy, k, D, S, UB, params, crystal, ...}
                           from eco (``JFView``); a change starts a new position
POST /api/config           {geometry, rois, laser_key, bin, address, block, interval}
POST /api/roi              {name, x1, x2, y1, y2}  /  {name, ranges: {axis: [lo, hi]}}
                           /  {name, bbox_of: region, margin}: the rectangle enclosing it now
                           (region ROI: ranges of tth, azimuth, gamma, delta, q, ...;
                           its pixel mask follows the position)  /  {name, remove: true}
POST /api/reset            {what: "accumulation" | "history" | "trace" | "all"}
POST /api/dap              {show: bool} (eco reads DAP's ROIs for the page) /
                           {write: true, target: "dap" | "daq"}: eco writes the viewer's
                           ROIs to DAP (online processing) or to the DAQ's storage ROIs
                           (data files hold only the ROI crops; {clear: true}: full images)
                           (regions: "bbox" -> as their enclosing rectangles).
                           Only eco can: this process never talks to DAP, and
                           eco refuses if JungfrauLive.allow_dap_write is False
POST /api/acquire          {n, timeout}: waits for n new frames, returns their
                           ROI sums and means (the scan counter uses this)
POST /api/stop             ends the process
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import math
import queue
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np

logger = logging.getLogger("jfview")

HERE = Path(__file__).resolve().parent


def _load_live():
    """eco/detector/jungfrau_live.py without importing eco."""
    mod = sys.modules.get("eco.detector.jungfrau_live")
    if mod is not None:
        return mod
    name = "_jfview_jungfrau_live"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, HERE.parent / "detector" / "jungfrau_live.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _finite(x):
    return None if x is None or not np.isfinite(x) else float(x)


def default_laser(metadata):
    """Laser on/off of a frame: ``laser_on`` in the metadata (DAP's key);
    None = unknown (the frame counts for "all" only)."""
    v = metadata.get("laser_on")
    return None if v is None else bool(v)


# --- accumulation ---------------------------------------------------------------------------


class Binner:
    """NaN-aware block sums of (h, w) images into (h/b, w/b) bins."""

    def __init__(self, shape, b):
        self.shape, self.b = tuple(shape), int(b)
        h, w = self.shape
        self.out = (math.ceil(h / b), math.ceil(w / b))
        self.pad = (self.out[0] * b - h, self.out[1] * b - w)

    def __call__(self, img):
        b = self.b
        if b == 1:
            f = np.isfinite(img)
            return np.where(f, img, 0).astype(np.float64), f.astype(np.int32)
        a = np.pad(img, ((0, self.pad[0]), (0, self.pad[1])), constant_values=np.nan)
        a = a.reshape(self.out[0], b, self.out[1], b)
        f = np.isfinite(a)
        return np.where(f, a, 0).sum(axis=(1, 3)), f.sum(axis=(1, 3))


class Accumulator:
    """Mean images since the last reset: all frames, laser on, laser off,
    plus the last frame; all binned."""

    CHANNELS = ("last", "all", "on", "off")

    def __init__(self):
        self.binner = None
        self.lock = threading.Lock()
        self.version = 0
        self.reset()

    def reset(self):
        with getattr(self, "lock", threading.Lock()):
            self.sums = {}
            self.counts = {}
            self.n = {"all": 0, "on": 0, "off": 0}
            self.last = None
            self._block, self._bs, self._bc = None, None, None
            self.version = getattr(self, "version", 0) + 1

    def add(self, img, laser, b, block=None):
        """``block``: the frame's block (first frame number) in block mode;
        "last" is then the mean of the block so far, not one frame."""
        if self.binner is None or self.binner.shape != img.shape or self.binner.b != b:
            self.binner = Binner(img.shape, b)
            self.reset()
        s, c = self.binner(img)
        with self.lock:
            if block is None or block != self._block:
                self._block, self._bs, self._bc = block, s.copy(), c.copy()
            else:
                self._bs += s
                self._bc += c
            with np.errstate(invalid="ignore", divide="ignore"):
                self.last = np.where(self._bc > 0, self._bs / np.maximum(self._bc, 1), np.nan).astype(np.float32)
            keys = ["all"] + ([] if laser is None else ["on" if laser else "off"])
            for k in keys:
                if k not in self.sums:
                    self.sums[k] = np.zeros(s.shape)
                    self.counts[k] = np.zeros(c.shape, np.int64)
                self.sums[k] += s
                self.counts[k] += c
                self.n[k] += 1
            self.version += 1

    def frame(self):
        """float32 [4, h, w] (last, all, on, off) or None."""
        with self.lock:
            if self.last is None:
                return None
            out = [self.last]
            for k in ("all", "on", "off"):
                if k in self.sums:
                    with np.errstate(invalid="ignore", divide="ignore"):
                        out.append(np.where(self.counts[k] > 0, self.sums[k] / np.maximum(self.counts[k], 1),
                                            np.nan).astype(np.float32))
                else:
                    out.append(np.full(self.last.shape, np.nan, np.float32))
            return np.stack(out), dict(self.n), self.version


class RoiStats:
    """Per-position ROI sums: all / laser on / laser off."""

    def __init__(self, names):
        self.names = list(names)
        self.s = {k: np.zeros(len(self.names)) for k in ("all", "on", "off")}
        self.n = {"all": 0, "on": 0, "off": 0}

    def add(self, values, laser):
        for k in ["all"] + ([] if laser is None else ["on" if laser else "off"]):
            self.s[k] += values
            self.n[k] += 1

    def means(self):
        out = {}
        for k in ("all", "on", "off"):
            for i, name in enumerate(self.names):
                out[f"{name}.{k}"] = _finite(self.s[k][i] / self.n[k]) if self.n[k] else None
        for name in self.names:
            on, off = out[f"{name}.on"], out[f"{name}.off"]
            out[f"{name}.diff"] = None if on is None or off is None else on - off
        out.update({f"n.{k}": v for k, v in self.n.items()})
        return out


# --- the server ---------------------------------------------------------------------------


class JFViewServer:
    MAX_QUEUE = 250
    def __init__(self, address=None, host="127.0.0.1", port=0, bin=None, geometry=None, rois=None,
                 laser=default_laser, title="jfview", max_trace=20000, max_display_px=300_000,
                 block=10, interval=1.0):
        live = _load_live()
        self._live = live
        self.address = address
        self.host, self.port = host, port
        self.bin = bin  # None: chosen from the frame size
        # stream use: blocks of ``block`` consecutive frames every ``interval``
        # s (0: full stream), see jungfrau_live.JFStreamReceiver
        self.block, self.interval = int(block), float(interval)
        self.max_display_px = max_display_px
        self.geometry = (geometry if isinstance(geometry, dict) else
                         (geometry.to_dict() if geometry is not None else live.DetectorGeometry().to_dict()))
        self.rois = {}
        for name, r in (rois or {}).items():
            self.rois[name] = live.roi_from_spec(name, r)
        self.laser = laser
        self.title = title
        self.planes = None  # default planes of the page: [[u, v, w, name, c], ...]
        self.receiver = None
        self.processor = live.JFImageProcessor()
        self.acc = Accumulator()
        self.position = {"id": 0, "angles": {}, "energy": None, "params": {}, "t": time.time()}
        self.position_version = 0
        self.config_version = 0
        self.history = []          # finished positions
        self._pos_stats = RoiStats(self.rois)
        self.trace = deque(maxlen=max_trace)
        self._trace_index = 0
        self._acquisitions = []
        self._lock = threading.RLock()
        # frames waiting for the worker: room for a whole block (the block
        # mean needs all of it), at most MAX_QUEUE (~3 MB each for 1.5M)
        self._queue = queue.Queue()
        self._stop = threading.Event()
        self.n_processed = 0
        self.n_dropped = 0
        self.full_shape = None
        self._region_coords = (None, None)  # (key, full-resolution pixel coordinates) for region ROIs
        self.httpd = None
        # ROI sync with eco (jf.live): what eco reported last, and when
        self.roi_auto_sync = True  # page -> eco without a click
        self.eco_rois = None
        self.eco_applied_version = None
        self.eco_time = 0.0
        self._eco_request = None  # "to_eco": eco should take the viewer's ROIs
        self._roi_since = {n: 0 for n in self.rois}  # n_processed when each ROI was set
        # DAP: the page asks, eco does it (and reports back). This process
        # never talks to DAP itself.
        self.dap_show = False      # eco should read DAP's ROIs for the page
        self._dap_request = None   # {"id", "rois": [[x1, x2, y1, y2], ...], "names"}: eco should write them
        self._dap_id = 0
        self.dap_report = {}       # from eco: allowed, available, detector, rois, read_time, write

    # lifecycle
    def start(self):
        self._worker = threading.Thread(target=self._work, name="jfview-worker", daemon=True)
        self._worker.start()
        if self.address:
            self.connect(self.address)
        server = self

        class Handler(_Handler):
            jfview = server

        self.httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, name="jfview-http", daemon=True).start()
        return self

    @property
    def url(self):
        host = "127.0.0.1" if self.host in ("0.0.0.0", "") else self.host
        return f"http://{host}:{self.port}/"

    def stop(self):
        self._stop.set()
        if self.receiver is not None:
            self.receiver.stop()
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()

    def connect(self, address):
        if self.receiver is not None:
            self.receiver.stop()
        self.address = address
        self.receiver = self._live.JFStreamReceiver(address, buffer_size=4, processor=self.processor,
                                                    block=self.block, interval=self.interval)
        self.receiver.listeners.append(self._on_frame)
        self.receiver.start()

    def _on_frame(self, metadata, raw):
        if self._queue.qsize() >= max(8, min(2 * self.block, self.MAX_QUEUE)):
            self.n_dropped += 1  # the worker is behind: drop, the display only needs the latest
            return
        self._queue.put_nowait((metadata, raw))

    # frame work
    def _work(self):
        while not self._stop.is_set():
            try:
                metadata, raw = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self.process(metadata, raw)
            except Exception:
                logger.exception("frame processing failed")

    def _auto_bin(self, shape):
        b = 1
        while (shape[0] / b) * (shape[1] / b) > self.max_display_px:
            b += 1
        return b

    def process(self, metadata, raw, img=None):
        """One frame: (metadata, raw) from the stream, or a processed ``img``."""
        if img is None:
            img = self.processor(raw, metadata)
        laser = self.laser(metadata)
        self.full_shape = img.shape
        b = self.bin or self._auto_bin(img.shape)
        self.acc.add(img, laser, b, metadata.get("block"))
        with self._lock:
            names = list(self.rois)
            self._bind_regions(img.shape)
            vals = np.array([self._roi_sum(self.rois[n], img) for n in names]) if names else np.zeros(0)
            if names != self._pos_stats.names:
                self._pos_stats = RoiStats(names)
            self._pos_stats.add(vals, laser)
            self._trace_index += 1
            self.trace.append({"i": self._trace_index, "t": time.time(), "pulse_id": metadata.get("pulse_id"),
                               "laser": laser, "pos": self.position["id"], "block": metadata.get("block"),
                               **{n: _finite(v) for n, v in zip(names, vals)}})
            for a in self._acquisitions:
                a["frames"].append((laser, vals, names))
                if len(a["frames"]) >= a["n"]:
                    a["done"].set()
            self.n_processed += 1

    # region ROIs: ranges of pixel coordinates, a pixel mask per position
    def _region_key(self, shape):
        p = self.position
        return (p["id"], json.dumps(self.geometry, sort_keys=True), tuple(shape))

    def region_coordinates(self, shape=None):
        """Full-resolution pixel coordinates at the current position (from
        the matrices eco sends), None while no position is known."""
        shape = tuple(shape or self.full_shape or ())
        p = self.position
        if len(shape) < 2 or not (p.get("D") and p.get("S") and p.get("k")):
            return None
        key = self._region_key(shape)
        if self._region_coords[0] != key:
            live = self._live
            g = live.DetectorGeometry(**{k: tuple(v) if isinstance(v, list) else v for k, v in self.geometry.items()})
            c = live.coordinates_from_matrices(shape, g, p["D"], p["S"], p["k"], p.get("beam"), p.get("UB"))
            self._region_coords = (key, c)
        return self._region_coords[1]

    def _bind_regions(self, shape):
        """Pixel masks of the region ROIs for this frame shape and position
        (lock held); recomputed only when one of them changes."""
        regions = [r for r in self.rois.values() if isinstance(r, self._live.RegionRoi)]
        if not regions:
            return
        key = self._region_key(shape)
        todo = [r for r in regions if r.bound_key != key]
        if not todo:
            return
        coords = self.region_coordinates(shape)
        for r in todo:
            try:
                if coords is None:
                    r._mask, r.bound_key = None, None
                else:
                    r.bind(coords, key)
            except KeyError:  # e.g. h/k/l without a UB
                r._mask, r.bound_key = None, None

    def _region_bbox(self, r, margin=0, name=None):
        """Enclosing rectangle of a region at the current position (lock held),
        None if it selects nothing; ValueError while no frame / position."""
        if not self.full_shape:
            raise ValueError("no frame yet: the pixel space is not known")
        self._bind_regions(self.full_shape)
        if not r.bound:
            raise ValueError(f"{r.name!r} has no pixel map yet (no position from eco)")
        return r.bbox(margin, name=name)

    def region_boxes(self):
        """{region name: {"rect": [x1, x2, y1, y2] or None, "fill": selected /
        box pixels}} at the current position (lock held; cached per mask)."""
        out, cache = {}, getattr(self, "_box_cache", {})
        for n, r in self.rois.items():
            if not isinstance(r, self._live.RegionRoi) or not r.bound:
                continue
            key = (n, r.bound_key, json.dumps(r.spec()))
            if key not in cache:
                b = r.bbox()
                cache[key] = {"rect": b.spec() if b else None, "fill": round(r.fill_fraction(), 4)}
            out[n] = cache[key]
        self._box_cache = {k: v for k, v in cache.items() if k[0] in out}
        return out

    def _roi_sum(self, r, img):
        if isinstance(r, self._live.RegionRoi) and not r.bound:
            return np.nan  # no position yet (or no UB for h/k/l)
        return r.sum(img)

    def roi_mask(self, name, shape=None):
        """Boolean pixel map of ROI ``name`` at the current position, in the
        full-resolution pixel space."""
        with self._lock:
            r = self.rois[name]
            shape = tuple(shape or self.full_shape or ())
            if len(shape) < 2:
                raise ValueError("no frame yet: the pixel space is not known")
            if isinstance(r, self._live.RegionRoi):
                self._bind_regions(shape)
                return r.mask(shape)
            return r.mask(shape)

    # position, config
    def set_position(self, msg):
        """A new diffractometer position (angles, energy, params differ):
        the current one goes to the history and accumulation restarts."""
        with self._lock:
            new = {k: msg.get(k) for k in ("angles", "energy", "k", "D", "S", "UB", "params", "crystal",
                                             "cell", "beam", "up")}
            new["params"] = new.get("params") or {}
            same = (self._close(new.get("angles"), self.position.get("angles"))
                    and self._close(new.get("params"), self.position.get("params"))
                    and self._close({"e": new.get("energy")}, {"e": self.position.get("energy")})
                    and new.get("UB") == self.position.get("UB"))
            if same:
                return False
            self._finish_position()
            self.position = {**new, "id": self.position["id"] + 1, "t": time.time()}
            self.position_version += 1
            self.acc.reset()
            return True

    @staticmethod
    def _close(a, b, tol=1e-4):
        a, b = a or {}, b or {}
        if set(a) != set(b):
            return False
        for k in a:
            x, y = a[k], b[k]
            if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                if abs(x - y) > tol:
                    return False
            elif x != y:
                return False
        return True

    def _finish_position(self):
        st = self._pos_stats
        if st.n["all"]:
            p = self.position
            self.history.append({"pos": p["id"], "t": p["t"], **{f"angle.{k}": v for k, v in (p.get("angles") or {}).items()},
                                 **{f"param.{k}": v for k, v in (p.get("params") or {}).items()},
                                 "energy": p.get("energy"), **st.means()})
        self._pos_stats = RoiStats(list(self.rois))

    def set_config(self, msg):
        with self._lock:
            if "geometry" in msg and msg["geometry"]:
                self.geometry = {**self.geometry, **msg["geometry"]}
            if "rois" in msg and msg["rois"] is not None:
                self._set_rois({n: self._live.roi_from_spec(n, r) for n, r in msg["rois"].items()})
            if msg.get("planes"):
                self.planes = msg["planes"]
            if msg.get("bin"):
                self.bin = int(msg["bin"])
            if msg.get("block") is not None or msg.get("interval") is not None:
                block = self.block if msg.get("block") is None else int(msg["block"])
                interval = self.interval if msg.get("interval") is None else float(msg["interval"])
                if block < 0 or (block and block != 10 ** (len(str(block)) - 1)) or interval < 0:
                    raise ValueError(f"block must be 0 or a power of ten, interval >= 0: {block}, {interval}")
                if self.receiver is not None:
                    self.receiver.set_block(block, interval)  # validates
                self.block, self.interval = block, interval
            if msg.get("laser_key"):
                key = msg["laser_key"]
                self.laser = lambda md, key=key: (None if md.get(key) is None else bool(md.get(key)))
            self.config_version += 1
        if msg.get("address"):
            self.connect(msg["address"])

    def set_roi(self, msg):
        with self._lock:
            name = msg["name"]
            rois = dict(self.rois)
            if msg.get("remove"):
                rois.pop(name, None)
            elif msg.get("bbox_of"):
                # the rectangle enclosing every pixel a region selects now
                src = self.rois.get(msg["bbox_of"])
                if not isinstance(src, self._live.RegionRoi):
                    raise ValueError(f"{msg['bbox_of']!r} is not a region ROI")
                rect = self._region_bbox(src, msg.get("margin", 0), name)
                if rect is None:
                    raise ValueError(f"{msg['bbox_of']!r} selects no pixel at this position")
                rois[name] = rect
            elif "ranges" in msg:
                rg = msg["ranges"]
                unknown = set(rg) - set(self._live.COORDINATES)
                if not rg or unknown:
                    raise ValueError(f"region ROI {name!r}: ranges of {list(self._live.COORDINATES)}, got {list(rg)}")
                rois[name] = self._live.RegionRoi(rg, name=name)
            else:
                rois[name] = self._live.Roi(msg["x1"], msg["x2"], msg["y1"], msg["y2"], name=name)
            self._set_rois(rois)
            self.config_version += 1

    def _set_rois(self, rois):
        """Replace the ROIs (lock held); evaluation counts restart for changed ones."""
        old = {n: r.spec() for n, r in self.rois.items()}
        self.rois = rois
        self._roi_since = {n: (self._roi_since.get(n, 0) if old.get(n) == r.spec() else self.n_processed)
                           for n, r in rois.items()}
        self._pos_stats = RoiStats(list(self.rois))

    # ROI sync with eco
    def eco_report(self, msg):
        """eco (JFView's feeder) reports jf.live's ROIs and the config version
        it applied; the answer says what the viewer has and what eco should do."""
        with self._lock:
            self.eco_rois = {n: (dict(r) if isinstance(r, dict) else list(r)) for n, r in (msg.get("rois") or {}).items()}
            self.eco_applied_version = msg.get("applied_version")
            self.eco_time = time.time()
            request, self._eco_request = self._eco_request, None
            if isinstance(msg.get("dap"), dict):
                self.dap_report = msg["dap"]
                w = self.dap_report.get("write")
                if self._dap_request and w and w.get("id") == self._dap_request["id"]:
                    self._dap_request = None  # done (or failed): eco reported on it
            return {"config_version": self.config_version, "request": request, "auto": self.roi_auto_sync,
                    "rois": self.roi_specs(), "geometry": self.geometry,
                    "dap_show": self.dap_show, "dap_request": self._dap_request}

    def dap(self, msg):
        """From the page: {"show": bool} and / or {"write": true} (eco writes
        the ROIs the viewer has now, in this order, to DAP). Region ROIs are
        left out, or with {"regions": "bbox"} sent as the rectangles
        enclosing their pixels at the current position."""
        with self._lock:
            if "show" in msg:
                self.dap_show = bool(msg["show"])
            if msg.get("write"):
                target = msg.get("target", "dap")
                if target not in ("dap", "daq"):
                    raise ValueError(f"target: 'dap' (online processing) or 'daq' (data storage), not {target!r}")
                if not self.roi_sync_state()["connected"]:
                    raise ValueError("no eco session attached: only eco writes to DAP / the DAQ")
                rects, boxed = {}, []
                for n, r in self.rois.items():
                    if isinstance(r, self._live.Roi):
                        rects[n] = r
                    elif msg.get("regions") == "bbox":
                        b = self._region_bbox(r, msg.get("margin", 0))
                        if b is not None:
                            rects[n] = b
                            boxed.append(n)
                if not rects and not (target == "daq" and msg.get("clear")):
                    raise ValueError("no rectangle ROIs to write (DAP / DAQ take rectangles only)"
                                     if self.rois else "no ROIs to write")
                if target == "daq" and msg.get("clear"):
                    rects, boxed = {}, []
                self._dap_id += 1
                self._dap_request = {"id": self._dap_id, "names": list(rects),
                                     "rois": [list(r.as_dap()) for r in rects.values()],
                                     "skipped": [n for n in self.rois if n not in rects], "boxed": boxed,
                                     "target": target, "force": bool(msg.get("force")),
                                     "shape": list(self.full_shape) if self.full_shape else None}
            return self.dap_state()

    def roi_specs(self):
        """{name: [x1, x2, y1, y2] or {"ranges": {axis: [lo, hi]}}}"""
        return {n: r.spec() for n, r in self.rois.items()}

    def dap_state(self):
        connected = self.eco_time > 0 and time.time() - self.eco_time < 5
        return {**(self.dap_report if connected else {}), "connected": connected, "show": self.dap_show,
                "pending": self._dap_request is not None}

    def roi_sync(self, msg):
        """From the page: direction "to_eco" (eco takes the viewer's ROIs at its
        next report), "from_eco" (the viewer takes eco's), or {"auto": bool}."""
        with self._lock:
            if "auto" in msg:
                self.roi_auto_sync = bool(msg["auto"])
            d = msg.get("direction")
            if d == "to_eco":
                self._eco_request = "to_eco"
            elif d == "from_eco":
                if self.eco_rois is None:
                    raise ValueError("no ROIs reported by eco yet")
                self._set_rois({n: self._live.roi_from_spec(n, r) for n, r in self.eco_rois.items()})
                self.config_version += 1
            return self.roi_sync_state()

    def roi_sync_state(self):
        mine = self.roi_specs()
        connected = self.eco_time > 0 and time.time() - self.eco_time < 5
        eco = self.eco_rois if connected else None
        last = self.trace[-1] if self.trace else {}
        return {
            "connected": connected,
            "age": (time.time() - self.eco_time) if self.eco_time else None,
            "auto": self.roi_auto_sync,
            "pending_request": self._eco_request,
            "eco_rois": eco,
            "in_sync": eco is not None and eco == mine,
            "only_viewer": sorted(set(mine) - set(eco or {})),
            "only_eco": sorted(set(eco or {}) - set(mine)),
            "different": sorted(n for n in set(mine) & set(eco or {}) if mine[n] != eco[n]),
            "frames": {n: self.n_processed - self._roi_since.get(n, 0) for n in self.rois},
            "last": {n: last.get(n) for n in self.rois},
        }

    def reset(self, what="accumulation"):
        with self._lock:
            if what in ("accumulation", "all"):
                self.acc.reset()
                self._pos_stats = RoiStats(list(self.rois))
            if what in ("history", "all"):
                self.history = []
            if what in ("trace", "all"):
                self.trace.clear()

    def acquire(self, n=10, timeout=30.0):
        """ROI sums of the next n frames: per ROI mean/sem/n of all, on, off and on-off."""
        a = {"n": int(n), "frames": [], "done": threading.Event()}
        with self._lock:
            self._acquisitions.append(a)
        try:
            ok = a["done"].wait(timeout)
        finally:
            with self._lock:
                self._acquisitions.remove(a)
        frames = a["frames"][: a["n"]]
        out = {"n": len(frames), "complete": bool(ok), "position": self.position["id"]}
        if not frames:
            return out
        names = frames[-1][2]
        for i, name in enumerate(names):
            for key, sel in (("all", lambda l: True), ("on", lambda l: l is True), ("off", lambda l: l is False)):
                v = np.array([f[1][i] for f in frames if sel(f[0]) and f[2] == names], float)
                out[f"{name}.{key}"] = _finite(v.mean()) if v.size else None
                out[f"{name}.{key}.sem"] = _finite(v.std(ddof=1) / np.sqrt(v.size)) if v.size > 1 else None
                out[f"{name}.{key}.n"] = int(v.size)
            on, off = out[f"{name}.on"], out[f"{name}.off"]
            out[f"{name}.diff"] = None if on is None or off is None else on - off
        return out

    # views for the API
    def state(self):
        r = self.receiver
        frame = self.acc
        with self._lock:
            return {
                "title": self.title,
                "status": {
                    "address": self.address,
                    "state": r.state if r else "not connected",
                    "received": r.n_received if r else 0,
                    "rate": r.rate if r else 0.0,
                    "processed": self.n_processed,
                    "dropped": self.n_dropped,
                    "handler": bool(self.processor.handler),
                    "block": self.block,
                    "interval": self.interval,
                    "blocks": r.n_blocks if r else 0,
                    "missed": r.n_missed if r else 0,
                    "frame_rate": r.frame_rate if r else None,
                },
                "position": self.position,
                "position_version": self.position_version,
                "config_version": self.config_version,
                "frame_version": frame.version,
                "n": dict(frame.n),
                "full_shape": list(self.full_shape) if self.full_shape else None,
                "bin": frame.binner.b if frame.binner else None,
                "geometry": self.geometry,
                "rois": self.roi_specs(),
                "region_boxes": self.region_boxes(),
                "roi_sync": self.roi_sync_state(),
                "dap": self.dap_state(),
                "history_len": len(self.history),
                "trace_index": self._trace_index,
            }


class _Handler(BaseHTTPRequestHandler):
    jfview: JFViewServer = None
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # quiet
        pass

    def handle(self):
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError):
            pass  # the browser went away mid-request

    def _send(self, body: bytes, ctype="application/json", headers=None, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(json.dumps(obj, allow_nan=False, default=_json_default).encode(), code=code)

    def do_GET(self):
        s = self.jfview
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                from_assets = _assets().page_html({"title": s.title, "planes": s.planes})
                self._send(from_assets.encode(), "text/html; charset=utf-8")
            elif u.path == "/api/state":
                self._json(s.state())
            elif u.path == "/api/frame":
                got = s.acc.frame()
                if got is None:
                    self._send(b"", "application/octet-stream", {"X-Meta": json.dumps({"empty": True})})
                    return
                arr, n, version = got
                meta = {"shape": list(arr.shape), "n": n, "version": version, "bin": s.acc.binner.b,
                        "full_shape": list(s.full_shape), "position": s.position["id"]}
                self._send(np.ascontiguousarray(arr, "<f4").tobytes(), "application/octet-stream",
                           {"X-Meta": json.dumps(meta)})
            elif u.path == "/api/trace":
                since = int(q.get("since", [0])[0])
                with s._lock:
                    rows = [r for r in s.trace if r["i"] > since]
                self._json({"rows": rows[-5000:], "rois": list(s.rois)})
            elif u.path == "/api/roi_mask":
                # boolean pixel map of one ROI at the current position, full
                # resolution: one byte per pixel (0/1), shape in X-Meta
                name = q.get("name", [""])[0]
                if name not in s.rois:
                    self._json({"error": f"no ROI {name!r}"}, 404)
                    return
                m = s.roi_mask(name)
                meta = {"name": name, "shape": list(m.shape), "n_pixels": int(m.sum()),
                        "position": s.position["id"], "spec": s.rois[name].spec()}
                self._send(np.ascontiguousarray(m, np.uint8).tobytes(), "application/octet-stream",
                           {"X-Meta": json.dumps(meta)})
            elif u.path == "/api/history":
                with s._lock:
                    rows = list(s.history)
                    cur = s._pos_stats
                    if cur.n["all"]:
                        p = s.position
                        rows.append({"pos": p["id"], "t": p["t"], "current": True,
                                     **{f"angle.{k}": v for k, v in (p.get("angles") or {}).items()},
                                     **{f"param.{k}": v for k, v in (p.get("params") or {}).items()},
                                     "energy": p.get("energy"), **cur.means()})
                self._json({"rows": rows})
            else:
                self._json({"error": f"no {u.path}"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            logger.exception("GET failed")
            self._json({"error": repr(e)}, 500)

    def do_POST(self):
        s = self.jfview
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        try:
            msg = json.loads(self.rfile.read(n) or b"{}")
            if u.path == "/api/position":
                self._json({"new": s.set_position(msg), "id": s.position["id"]})
            elif u.path == "/api/config":
                s.set_config(msg)
                self._json({"ok": True})
            elif u.path == "/api/eco":
                self._json(s.eco_report(msg))
            elif u.path == "/api/roi_sync":
                self._json(s.roi_sync(msg))
            elif u.path == "/api/dap":
                try:
                    self._json(s.dap(msg))
                except ValueError as e:
                    self._json({"error": str(e)})
            elif u.path == "/api/roi":
                s.set_roi(msg)
                self._json({"ok": True, "rois": s.roi_specs()})
            elif u.path == "/api/reset":
                s.reset(msg.get("what", "accumulation"))
                self._json({"ok": True})
            elif u.path == "/api/acquire":
                self._json(s.acquire(msg.get("n", 10), msg.get("timeout", 30)))
            elif u.path == "/api/stop":
                self._json({"ok": True})
                threading.Thread(target=s.stop, daemon=True).start()
            else:
                self._json({"error": f"no {u.path}"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            logger.exception("POST failed")
            self._json({"error": repr(e)}, 500)


def _json_default(o):
    if isinstance(o, np.ndarray):
        return o.tolist()
    if isinstance(o, (np.floating, np.integer)):
        return o.item()
    return str(o)


def _assets():
    name = "_jfview_assets"
    if name in sys.modules:
        return sys.modules[name]
    try:
        from eco.jfview import assets  # in-process use
        return assets
    except Exception:
        spec = importlib.util.spec_from_file_location(name, HERE / "assets.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod


def main(argv=None):
    p = argparse.ArgumentParser(description="jfview frame process")
    p.add_argument("--address", help="ZMQ stream (tcp://host:port)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--bin", type=int, default=None)
    p.add_argument("--block", type=int, default=10,
                   help="consecutive frames per block (1, 10, 100, 1000; 0: full stream)")
    p.add_argument("--interval", type=float, default=1.0, help="seconds between blocks")
    p.add_argument("--config", help="JSON: geometry, rois, laser_key, title")
    p.add_argument("--parent-pid", type=int, default=None, help="exit when this process is gone")
    a = p.parse_args(argv)
    cfg = json.loads(a.config) if a.config else {}
    logging.basicConfig(level=logging.INFO, format="jfview %(levelname)s %(message)s")
    s = JFViewServer(a.address, a.host, a.port, a.bin, cfg.get("geometry"), cfg.get("rois"),
                     title=cfg.get("title", "jfview"), block=a.block, interval=a.interval)
    if cfg.get("laser_key") or cfg.get("planes"):
        s.set_config({k: cfg[k] for k in ("laser_key", "planes") if cfg.get(k)})
    s.start()
    print(f"JFVIEW_PORT {s.port}", flush=True)  # the client waits for this line
    try:
        while not s._stop.is_set():
            time.sleep(0.5)
            if a.parent_pid and not _alive(a.parent_pid):   # the eco session is gone
                s.stop()
    except KeyboardInterrupt:
        s.stop()


def _alive(pid):
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


if __name__ == "__main__":
    del sys.path[0]  # nothing in eco/jfview may shadow a module this process imports
    main()
