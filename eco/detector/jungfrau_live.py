"""Live JUNGFRAU images in eco, from the stream that streamvis shows.

``jf.live`` (on every :class:`eco.detector.jungfrau.Jungfrau`) subscribes to
the detector's visualisation stream the same way streamvis does
(``streamvis --stream-format sf-daq-jf``): a ZMQ SUB socket receiving
two-part messages, JSON metadata (``type``, ``shape``, ``detector_name``,
``gain_file``, ``pedestal_file``, ``module_map``, ``daq_rec``,
``pulse_id``, ...) followed by the raw image bytes. Raw JUNGFRAU frames
(uint16) are converted to keV with geometry and pixel mask exactly as
streamvis does, with ``jungfrau_utils.JFDataHandler``; without
``jungfrau_utils`` the frames are used as they come.

On top of the images, eco adds:

- **ROIs** in image pixels (``jf.live.add_roi``, or drawn with the mouse:
  ``jf.live.select_roi("peak")``), read as sums/means/projections from live
  frames, and copied to the DAP online processing with
  ``jf.live.rois_to_dap()``.
- **Region ROIs**: ranges of pixel coordinates instead of a rectangle, e.g.
  a 2theta/azimuth sector, a gamma/delta box, a ``|q|`` ring
  (``jf.live.add_region_roi``, or drawn in the viewer's angular map);
  ``jf.live.pixel_mask(name, crystal=...)`` converts them to a boolean map
  in the original pixel space for the current diffractometer position.
- **Coordinates for every pixel** from the detector geometry (distance,
  beam centre, pixel size) and the diffractometer: scattering angle 2theta,
  azimuth, gamma/delta (the arm angles that point at the pixel), ``|q|``,
  q in the lab and sample frames and, with a recspace
  crystal (UB), ``h, k, l`` -- the same Bernina geometry (hklforge) as
  ``xrd.recspace`` / ``rob.recspace``.
- **Projections** of an image (or of a ROI) onto any one or two of these
  coordinates: ``jf.live.project("q")``, ``jf.live.project("h", "k",
  crystal=rob.recspace.si)``.

Everything except the receiver thread is plain numpy and works on any image
(``project(..., image=my_array)``), also offline.

Frames
------
Lab frame as in recspace: z+ along the beam, y+ up, x+ to the left looking
downstream. With all detector circles at 0 the detector face is
perpendicular to the beam at ``distance`` mm from the sample. The image
column index runs along ``fast_axis`` and the row index along ``slow_axis``
(defaults: columns to the right as seen from the sample, i.e. x-, rows up,
y+). Check these once with a known reflection or the direct beam; they are
settings, not constants.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import warnings
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

JF_PIXEL_SIZE_MM = 0.075

LABELS = {
    "tth": "2theta (deg)", "azimuth": "azimuth (deg)", "q": "|q| (1/A)",
    "gamma": "gamma (deg)", "delta": "delta (deg)",
    "qx_lab": "q_x lab (1/A)", "qy_lab": "q_y lab (1/A)", "qz_lab": "q_z lab (1/A)",
    "qx": "q_x sample (1/A)", "qy": "q_y sample (1/A)", "qz": "q_z sample (1/A)",
    "h": "h (r.l.u.)", "k": "k (r.l.u.)", "l": "l (r.l.u.)", "row": "row", "col": "column",
}

COORDINATES = {
    "tth": "scattering angle 2theta (deg)",
    "azimuth": "azimuth around the beam, 0 up, 90 towards lab x+ (deg)",
    "q": "|q| (1/A, 2 pi convention)",
    "gamma": "detector gamma that points the arm at the pixel: atan2(x, z) of k_out (deg)",
    "delta": "detector delta that points the arm at the pixel: asin(y) of k_out (deg)",
    "qx_lab": "q along lab x (1/A)",
    "qy_lab": "q along lab y (1/A)",
    "qz_lab": "q along lab z (1/A)",
    "qx": "q along x of the sample (phi) frame (1/A)",
    "qy": "q along y of the sample (phi) frame (1/A)",
    "qz": "q along z of the sample (phi) frame (1/A)",
    "h": "Miller index h (needs a crystal / UB)",
    "k": "Miller index k (needs a crystal / UB)",
    "l": "Miller index l (needs a crystal / UB)",
    "row": "image row (pixel)",
    "col": "image column (pixel)",
}


# coordinates that go once around the circle (-180..180): a region ROI
# with lo > hi on one of them wraps through +-180
PERIODIC = {"azimuth", "gamma"}


# --- stream ------------------------------------------------------------------------------


class JFImageProcessor:
    """Raw JUNGFRAU frame -> keV with geometry and mask, as streamvis' JFAdapter.

    Uses ``jungfrau_utils.JFDataHandler`` configured from the stream metadata
    (detector_name, gain_file, pedestal_file, module_map, daq_rec). Frames
    that are not raw JUNGFRAU (not uint16, no JF detector_name) or a missing
    ``jungfrau_utils`` give the image as float32.
    """

    def __init__(self, mask=True, gap_pixels=True, geometry=True):
        self.mask = mask
        self.gap_pixels = gap_pixels
        self.geometry = geometry
        self.handler = None
        self._warned = False

    def _update_handler(self, metadata):
        detector_name = metadata.get("detector_name")
        if not (detector_name and detector_name.startswith("JF")):
            self.handler = None
            return
        try:
            from jungfrau_utils import JFDataHandler
        except ImportError:
            if not self._warned:
                logger.warning("jungfrau_utils not installed: JF frames are used without conversion")
                self._warned = True
            self.handler = None
            return
        if self.handler is None or self.handler.detector_name != detector_name:
            try:
                self.handler = JFDataHandler(detector_name)
            except ValueError:
                logger.exception(f"cannot create a data handler for {detector_name}")
                self.handler = None
                return
        for key in ("gain_file", "pedestal_file"):
            value = metadata.get(key, "")
            try:
                setattr(self.handler, key, value)
            except Exception:
                logger.exception(f"cannot load {key} {value}")
                setattr(self.handler, key, "")
        module_map = metadata.get("module_map")
        self.handler.module_map = None if module_map is None else np.array(module_map)
        daq_rec = metadata.get("daq_rec")
        self.handler.highgain = False if daq_rec is None else bool(daq_rec & 0b1)

    def __call__(self, image, metadata):
        detector_name = metadata.get("detector_name") or ""
        if re.match("(^[A-Za-z]*).EG([0-9A-Za-z]*)", detector_name):  # Eiger, as streamvis
            return np.flipud(image).astype(np.float32)
        self._update_handler(metadata)
        if self.handler is None or image.dtype != np.uint16:
            return image.astype(np.float32, copy=True)
        out = self.handler.process(
            image,
            conversion=self.handler.can_convert(),
            mask=False,
            gap_pixels=self.gap_pixels,
            geometry=self.geometry,
        ).astype(np.float32, copy=False)
        if self.mask and self.handler.pixel_mask is not None:
            m = self.handler.get_pixel_mask(gap_pixels=self.gap_pixels, geometry=self.geometry)
            if m.shape == out.shape:
                out[~m.astype(bool)] = np.nan
        return out


# SwissFEL pulse ids count at 100 Hz, whatever the detector runs at
PULSE_ID_RATE_HZ = 100.0
FRAME_HEADER_PREFIX = b'{"frame":'


def block_prefix(start, block):
    """ZMQ subscription prefix that matches exactly the frames
    ``start .. start+block-1`` of sf-daq's visualisation stream.

    sf-stream writes the header as ``{"frame":<frame_index>,...``, and a PUB
    socket filters subscriptions on the sending side: only matching frames
    leave the DAQ node. ``block`` is a power of ten and ``start`` a multiple
    of it, so the block is "every frame number that starts with these
    digits"; a single frame (block 1) is closed with the comma.
    """
    block = int(block)
    k = len(str(block)) - 1
    if block != 10 ** k:
        raise ValueError(f"block must be a power of ten, not {block}")
    start = int(start)
    if start % block:
        raise ValueError(f"block start {start} is not a multiple of {block}")
    digits = str(start)
    if k == 0:
        return FRAME_HEADER_PREFIX + digits.encode() + b","
    if len(digits) <= k:
        raise ValueError(f"frame number {start} too small for blocks of {block}")
    return FRAME_HEADER_PREFIX + digits[:-k].encode()


class JFStreamReceiver:
    """Background ZMQ SUB receiver for the sf-daq JF visualisation stream.

    Keeps the last ``buffer_size`` frames as ``(metadata, raw_image)``;
    processing (keV, geometry, mask) happens only when a frame is asked for.
    A second subscriber next to streamvis does not disturb it (PUB/SUB).

    ``block`` sets how much of the stream is taken from the DAQ node:

    - ``block=10`` (default), 1, 100 or 1000: every ``interval`` seconds one
      block of that many *consecutive* frames, by subscribing to their frame
      numbers (:func:`block_prefix`). The DAQ node's PUB socket filters on
      the sending side, so the frames in between never leave it: 10 frames
      per second of a 1.5M JUNGFRAU are 30 MB/s instead of 150 MB/s at
      50 Hz, and nothing piles up in its send queue. Each frame's metadata
      gets ``block`` (first frame number) and ``block_size``.
    - ``block=0``: the full stream, every frame. On the DAQ node a slow
      subscriber (e.g. over an ssh tunnel) is not harmless: its send queue
      holds up to 1000 frames (~3 GB for 1.5M) before dropping.

    To find the current frame number and rate, block mode subscribes to
    everything until two frames arrived (plus whatever is in flight while
    the unsubscription travels), and again if two blocks in a row do
    not come (detector restarted, counter reset). The frame rate comes from
    the pulse ids (100 Hz) and is updated with every block.
    """

    def __init__(self, address, buffer_size=100, connection_mode="connect", processor=None, socks_proxy=None,
                 block=10, interval=1.0, lead=0.5):
        self.address = address
        # "host:port" of a SOCKS5 proxy, e.g. an ``ssh -D`` forward when working
        # away from the beamline network; default from $ECO_JF_SOCKS_PROXY
        self.socks_proxy = socks_proxy if socks_proxy is not None else os.environ.get("ECO_JF_SOCKS_PROXY")
        self.connection_mode = connection_mode
        self.buffer = deque(maxlen=buffer_size)
        self.processor = processor if processor is not None else JFImageProcessor()
        # block mode, read by the receiver thread at every new block: may be
        # changed while running (set_block)
        self.block = 0
        self.interval = 1.0
        self.set_block(block, interval)
        self.lead = lead  # s between subscribing and the block's first frame
        self.state = "stopped"
        self.n_received = 0
        self.n_blocks = 0      # complete (or ended by their last frame) blocks
        self.n_missed = 0      # blocks of which nothing came
        self.n_stray = 0       # frames outside any block (in flight after unsubscribing)
        self.n_discovery = 0   # full-stream subscriptions to learn the frame number
        self.frame_rate = None  # detector frames per second, from the pulse ids
        self.last_error = None
        self._times = deque(maxlen=50)
        # callables (metadata, raw_image) run in the receiver thread for every
        # frame: keep them short (e.g. put into a queue), see eco.jfview
        self.listeners = []
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread = None

    def set_block(self, block=None, interval=None):
        """Change block size (0: full stream) and/or interval; applies from
        the next block, also while running."""
        if block is not None:
            block = int(block)
            if block < 0 or (block and block != 10 ** (len(str(block)) - 1)):
                raise ValueError(f"block must be 0 (full stream) or a power of ten, not {block}")
            self.block = block
        if interval is not None:
            if float(interval) < 0:
                raise ValueError("interval must be >= 0")
            self.interval = float(interval)
        return self

    @property
    def mode(self):
        return "full stream" if not self.block else f"{self.block} frames every {self.interval:g} s"

    # lifecycle
    def start(self):
        if self.running:
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=f"jf-live {self.address}", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout=3):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
        self._thread = None
        self.state = "stopped"

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def _deliver(self, metadata, image):
        metadata["time_recv"] = datetime.now().isoformat()
        with self._cond:
            self.buffer.append((metadata, image))
            self.n_received += 1
            self._times.append(time.time())
            self.state = "receiving"
            self._cond.notify_all()
        for listener in list(self.listeners):
            try:
                listener(metadata, image)
            except Exception:
                logger.exception("jf live listener failed")

    def _run(self):
        import zmq

        ctx = zmq.Context.instance()
        sock = ctx.socket(zmq.SUB)
        sock.setsockopt(zmq.LINGER, 0)
        # block mode: room for a whole block, so it leaves the DAQ node's
        # send queue as fast as the network allows
        sock.setsockopt(zmq.RCVHWM, max(10, 2 * self.block + 10))
        if self.socks_proxy and self.connection_mode != "bind":
            sock.setsockopt_string(zmq.SOCKS_PROXY, self.socks_proxy)
        subs = set()

        def subscribe(prefix):
            if prefix not in subs:
                sock.setsockopt(zmq.SUBSCRIBE, prefix)
                subs.add(prefix)

        def unsubscribe(prefix):
            if prefix in subs:
                sock.setsockopt(zmq.UNSUBSCRIBE, prefix)
                subs.discard(prefix)

        ref = None        # (frame, wall time, pulse id) of a recently received frame
        # (arrival time, frame) of recent frames: the least delayed one tells
        # which frame the detector is at (arrival time alone would lag by
        # whatever queued in front, e.g. over a slow tunnel)
        seen = deque(maxlen=50)
        first = None      # (frame, pulse id): first frame while learning the frame number
        prev = (0, None)  # (frame, pulse id) of the last accepted frame, for the rate
        active = None     # the block subscribed to
        next_due = 0.0    # wall time the next block should start at
        misses = 0
        try:
            if self.connection_mode == "bind":
                sock.bind(self.address)
            else:
                sock.connect(self.address)
            poller = zmq.Poller()
            poller.register(sock, zmq.POLLIN)
            self.state = "polling"
            while not self._stop.is_set():
                now = time.time()
                block = self.block
                if not block:  # full stream
                    if active:
                        unsubscribe(active["prefix"])
                        active = None
                    subscribe(b"")
                elif ref is None:  # learn the frame number: everything until one frame came
                    if active:
                        unsubscribe(active["prefix"])
                        active = None
                    if b"" not in subs:
                        self.n_discovery += 1
                    subscribe(b"")
                else:
                    unsubscribe(b"")
                    if active is not None and now > active["deadline"]:
                        unsubscribe(active["prefix"])
                        logger.debug(f"block {active['start']} ended by its deadline with {active['got']} frames")
                        if active["got"]:
                            self.n_blocks += 1
                            misses = 0
                        else:
                            self.n_missed += 1
                            misses += 1
                        next_due = active["t"] + self.interval if active["got"] else now
                        active = None
                        if misses >= 2:  # counter reset or detector stopped: look again
                            ref, first, misses = None, None, 0
                            seen.clear()
                            continue
                    if active is None:
                        rate = self.frame_rate or PULSE_ID_RATE_HZ
                        t = max(next_due, now + self.lead)
                        offset = min(ta - f / rate for ta, f in seen) if seen else ref[1] - ref[0] / rate
                        start = -(-int(rate * (t - offset)) // block) * block
                        try:
                            prefix = block_prefix(start, block)
                        except ValueError as e:
                            self.state = f"error: {e}"
                            self._stop.wait(1)
                            continue
                        subscribe(prefix)
                        active = {"start": start, "n": block, "prefix": prefix, "t": t, "got": 0,
                                  "deadline": t + block / rate + 3 + self.lead}
                        logger.debug(f"block {start}+{block}: predicted for {t - now:.2f} s from now "
                                     f"(detector at frame {rate * (now - offset):.0f} now, {rate:.1f} Hz)")
                if not dict(poller.poll(100)).get(sock):
                    if self._times and time.time() - self._times[-1] > max(2, 2 * self.interval if block else 0):
                        self.state = "polling"
                    continue
                parts = sock.recv_multipart(copy=False)
                if len(parts) < 2:
                    continue
                head = bytes(parts[0].buffer)
                try:
                    metadata = json.loads(head)
                except Exception as e:
                    self.last_error = e
                    continue
                frame, pulse = metadata.get("frame"), metadata.get("pulse_id")
                if block and ref is None:
                    # the prefix filter needs the frame number right after it, digits
                    # only (compact json, as sf-stream writes it: no space)
                    if not (head.startswith(FRAME_HEADER_PREFIX + str(frame).encode()) and isinstance(frame, int)):
                        unsubscribe(b"")
                        self.state = (f"error: header does not start with {FRAME_HEADER_PREFIX.decode()}<frame number>, "
                                      "block mode impossible on this stream (block=0 for the full stream)")
                        self._stop.wait(2)
                        continue
                    seen.append((time.time(), frame))
                    if first is None or not (isinstance(pulse, int) and isinstance(first[1], int)
                                             and frame > first[0] and pulse > first[1]):
                        first = (frame, pulse)  # one more frame, for the rate
                    else:
                        self.frame_rate = PULSE_ID_RATE_HZ * (frame - first[0]) / (pulse - first[1])
                        ref, first = (frame, time.time(), pulse), None
                        unsubscribe(b"")
                        next_due = time.time()
                elif block:
                    if active is None or not isinstance(frame, int) or not (
                            active["start"] <= frame < active["start"] + active["n"]):
                        self.n_stray += 1
                        continue
                    seen.append((time.time(), frame))
                    active["got"] += 1
                    active["deadline"] = max(active["deadline"], time.time() + 3)
                    if isinstance(pulse, int) and isinstance(prev[1], int) and \
                            frame > prev[0] and pulse > prev[1]:
                        self.frame_rate = PULSE_ID_RATE_HZ * (frame - prev[0]) / (pulse - prev[1])
                    prev = (frame, pulse)
                    metadata["block"] = active["start"]
                    metadata["block_size"] = active["n"]
                    if frame == active["start"] + active["n"] - 1:  # its last frame: done
                        unsubscribe(active["prefix"])
                        self.n_blocks += 1
                        misses = 0
                        next_due = active["t"] + self.interval
                        active = None
                if len(parts[1].buffer) == 0:  # meta-only message of the reduced stream
                    continue
                try:
                    image = np.frombuffer(parts[1].buffer, dtype=metadata["type"]).reshape(metadata["shape"])
                except Exception as e:
                    self.last_error = e
                    continue
                if image.shape == (2, 2):  # sf-daq's dummy frames between real ones
                    continue
                self._deliver(metadata, image)
        except Exception as e:
            self.last_error = e
            self.state = f"error: {e}"
            logger.exception("jf live receiver stopped")
        finally:
            sock.close()

    # access
    @property
    def rate(self):
        """Received frames per second, over the last frames."""
        t = list(self._times)
        if len(t) < 2 or time.time() - t[-1] > 2:
            return 0.0
        return (len(t) - 1) / (t[-1] - t[0]) if t[-1] > t[0] else 0.0

    def wait_new(self, n=1, timeout=10.0):
        """The next ``n`` frames received from now on, as [(metadata, raw)]."""
        if not self.running:
            raise RuntimeError("the receiver is not running (start() / jf.live.connect())")
        with self._cond:
            start = self.n_received
            ok = self._cond.wait_for(lambda: self.n_received - start >= n, timeout)
            got = min(self.n_received - start, len(self.buffer))
            frames = list(self.buffer)[len(self.buffer) - got:]
        if not ok:
            raise TimeoutError(f"{len(frames)} of {n} frames from {self.address} within {timeout} s "
                               f"(state: {self.state})")
        return frames

    def latest(self, n=1):
        """The last ``n`` frames in the buffer, as [(metadata, raw)]."""
        with self._cond:
            return list(self.buffer)[-n:]

    def process(self, frames):
        return [self.processor(raw, md) for md, raw in frames]


# --- ROIs ----------------------------------------------------------------------------------


@dataclass
class Roi:
    """Rectangle in image pixels: columns x1..x2-1, rows y1..y2-1.

    Same order as the DAP settings (roi_x1, roi_x2, roi_y1, roi_y2) and
    ``Jungfrau.set_dap_rois``.
    """

    x1: int
    x2: int
    y1: int
    y2: int
    name: str = "roi"

    def __post_init__(self):
        self.x1, self.x2 = sorted((int(round(self.x1)), int(round(self.x2))))
        self.y1, self.y2 = sorted((int(round(self.y1)), int(round(self.y2))))

    @property
    def slices(self):
        return (slice(self.y1, self.y2), slice(self.x1, self.x2))

    @property
    def shape(self):
        return (self.y2 - self.y1, self.x2 - self.x1)

    def cut(self, image):
        return np.asarray(image)[(...,) + self.slices]

    def sum(self, image):
        return float(np.nansum(self.cut(image)))

    def mean(self, image):
        return float(np.nanmean(self.cut(image)))

    def projection_x(self, image):
        """Sum over rows: one value per column x1..x2-1."""
        return np.nansum(self.cut(image), axis=-2)

    def projection_y(self, image):
        """Sum over columns: one value per row y1..y2-1."""
        return np.nansum(self.cut(image), axis=-1)

    def mask(self, shape):
        m = np.zeros(shape, bool)
        m[self.slices] = True
        return m

    def as_dap(self):
        return (self.x1, self.x2, self.y1, self.y2)

    def spec(self):
        """JSON form (settings file, jfview): [x1, x2, y1, y2]."""
        return list(self.as_dap())

    def __repr__(self):
        return f"Roi({self.name!r}: x {self.x1}:{self.x2}, y {self.y1}:{self.y2})"


class RegionRoi:
    """ROI given by ranges of pixel coordinates (see ``COORDINATES``), e.g.
    a 2theta/azimuth sector, a gamma/delta box or a |q| ring::

        RegionRoi({"tth": (20, 24), "azimuth": (-30, 30)}, name="ring")
        RegionRoi({"gamma": (10, 14), "delta": (2, 5)})
        RegionRoi({"q": (2.1, 2.3)})                 # all azimuths

    A pixel belongs to it when every coordinate is in [lo, hi). On
    ``PERIODIC`` coordinates (azimuth, gamma) lo > hi wraps through 180.

    Which pixels that are depends on the diffractometer position and the
    geometry: ``mask(coords)`` gives the boolean map in the original pixel
    space for one set of coordinates (``pixel_coordinates``).
    ``bind(coords)`` keeps that map, after which ``sum``/``mean``/``cut``
    work on images like those of a ``Roi``.
    """

    def __init__(self, ranges, name="roi"):
        if not ranges:
            raise ValueError("a region ROI needs at least one coordinate range")
        self.ranges = {}
        for a, r in dict(ranges).items():
            lo, hi = (float(x) for x in r)
            if a not in PERIODIC:
                lo, hi = min(lo, hi), max(lo, hi)
            self.ranges[str(a)] = (lo, hi)
        self.name = name
        self._mask = None
        self.bound_key = None

    @property
    def axes(self):
        return tuple(self.ranges)

    def mask(self, coords):
        """Boolean pixel map (True = in the ROI) for these coordinates (a
        dict of arrays as from ``pixel_coordinates``). A shape instead of
        coordinates returns the bound map (see ``bind``)."""
        if not isinstance(coords, dict):
            m = self._need_mask()
            if tuple(coords)[-2:] != m.shape:
                raise ValueError(f"{self!r} is bound to shape {m.shape}, not {tuple(coords)}")
            return m.copy()
        missing = [a for a in self.ranges if a not in coords]
        if missing:
            hint = " (a crystal / UB is needed for h, k, l)" if set(missing) & set("hkl") else ""
            raise KeyError(f"no coordinate {missing}{hint}; available: {sorted(coords)}")
        m = None
        for a, (lo, hi) in self.ranges.items():
            v = np.asarray(coords[a], float)
            with np.errstate(invalid="ignore"):
                if a in PERIODIC and lo > hi:
                    inside = (v >= lo) | (v < hi)
                else:
                    inside = (v >= lo) & (v < hi)
            m = inside if m is None else m & inside
        return m

    def bind(self, coords, key=None):
        """Keep the pixel map for ``coords``; ``key`` marks what they were
        computed from (a later ``bind`` with the same key can be skipped)."""
        self._mask = self.mask(coords)
        self.bound_key = key
        return self

    @property
    def bound(self):
        return self._mask is not None

    def _need_mask(self):
        if self._mask is None:
            raise RuntimeError(f"{self!r} has no pixel map yet: it depends on the position "
                               f"(bind(coords) or JungfrauLive.pixel_mask)")
        return self._mask

    @property
    def n_pixels(self):
        return int(self._need_mask().sum())

    def cut(self, image):
        """The ROI's pixels (last two axes flattened to the selected ones)."""
        return np.asarray(image)[..., self._need_mask()]

    def sum(self, image):
        return float(np.nansum(self.cut(image)))

    def mean(self, image):
        c = self.cut(image)
        return float(np.nanmean(c)) if c.size else float("nan")

    def bbox(self, margin=0, name=None):
        """The smallest rectangle (``Roi``) holding every selected pixel of
        the bound map, widened by ``margin`` pixels (clipped to the image),
        e.g. for DAP, which only takes rectangles; None if no pixel is in it.
        It holds other pixels too (a whole ring gives nearly the full image)
        and is fixed: the region moves with the diffractometer, the box not."""
        m = self._need_mask()
        rows, cols = np.nonzero(m)
        if not rows.size:
            return None
        h, w = m.shape
        margin = int(margin)
        return Roi(max(cols.min() - margin, 0), min(cols.max() + 1 + margin, w),
                   max(rows.min() - margin, 0), min(rows.max() + 1 + margin, h), name=name or self.name)

    def fill_fraction(self):
        """Selected pixels / pixels of the bounding box: how much of the box
        the region really is (1: a rectangle anyway)."""
        b = self.bbox()
        return 0.0 if b is None else self.n_pixels / (b.shape[0] * b.shape[1])

    def spec(self):
        """JSON form (settings file, jfview): {"ranges": {axis: [lo, hi]}}."""
        return {"ranges": {a: [lo, hi] for a, (lo, hi) in self.ranges.items()}}

    def __eq__(self, other):
        return isinstance(other, RegionRoi) and other.ranges == self.ranges and other.name == self.name

    def __repr__(self):
        rg = ", ".join(f"{a} {lo:g}:{hi:g}" for a, (lo, hi) in self.ranges.items())
        return f"RegionRoi({self.name!r}: {rg})"


def roi_spec(roi):
    """JSON form of a ``Roi`` ([x1, x2, y1, y2]) or ``RegionRoi`` ({"ranges": ...})."""
    return roi.spec()


def roi_from_spec(name, spec):
    """``Roi`` or ``RegionRoi`` from its JSON form (also accepts an existing
    ROI, a dict with x1, x2, y1, y2, or one with "ranges")."""
    if isinstance(spec, (Roi, RegionRoi)):
        return spec
    if isinstance(spec, dict):
        if "ranges" in spec:
            return RegionRoi(spec["ranges"], name=name)
        if {"x1", "x2", "y1", "y2"} <= set(spec):
            return Roi(spec["x1"], spec["x2"], spec["y1"], spec["y2"], name=name)
        raise ValueError(f"ROI {name!r}: unknown form {spec!r}")
    return Roi(*spec, name=name)


# --- geometry ----------------------------------------------------------------------------


@dataclass
class DetectorGeometry:
    """Where the image pixels are, on the diffractometer's detector arm.

    distance       sample to detector face (mm), along the arm
    center         (col, row) of the pixel the arm points at (the direct beam
                   with all detector circles at 0), in image pixels
    pixel_size     mm, 0.075 for JUNGFRAU (geometry-corrected images)
    fast_axis      lab direction of increasing column, detector circles at 0
    slow_axis      lab direction of increasing row, detector circles at 0
    """

    distance: float = 500.0
    center: tuple = (0.0, 0.0)
    pixel_size: float = JF_PIXEL_SIZE_MM
    fast_axis: tuple = (-1.0, 0.0, 0.0)
    slow_axis: tuple = (0.0, 1.0, 0.0)

    def pixel_vectors(self, shape, rows=None, cols=None):
        """Sample->pixel vectors (mm), detector circles at 0: shape (..., 3)."""
        if rows is None or cols is None:
            rows, cols = np.indices(shape[-2:], dtype=float)
        rows, cols = np.asarray(rows, float), np.asarray(cols, float)
        f = np.asarray(self.fast_axis, float)
        s = np.asarray(self.slow_axis, float)
        n = np.cross(f, s)
        if n[2] < 0:  # the face normal points away from the sample, along the beam
            n = -n
        cx, cy = self.center
        return (
            self.distance * n
            + ((cols - cx) * self.pixel_size)[..., None] * f
            + ((rows - cy) * self.pixel_size)[..., None] * s
        )

    def to_dict(self):
        return {k: list(v) if isinstance(v, tuple) else v for k, v in asdict(self).items()}


def _geometry():
    from eco.utilities.recspace_calc import GEOMETRY

    return GEOMETRY


def _wavevector(energy_eV):
    from hklforge.geometry import wavevector

    return wavevector(energy_eV)


def pixel_coordinates(shape, geometry: DetectorGeometry, angles: dict, energy, ub=None, rows=None, cols=None):
    """Coordinates of every pixel (see ``COORDINATES``) as a dict of arrays.

    angles  diffractometer circles in degrees: mu, eta, chi, phi, gamma, delta
            (missing ones are 0)
    energy  eV
    ub      UB (2 pi convention, sample frame), e.g. ``crystal._ub()``, for
            qx/qy/qz and h/k/l
    """
    G = _geometry()
    a = {n: 0.0 for n in ("mu", "delta", "gamma", "eta", "chi", "phi")}
    a.update({k: float(v) for k, v in angles.items() if k in a})
    return coordinates_from_matrices(shape, geometry, G.detector_matrix(a), G.sample_matrix(a),
                                     _wavevector(energy), G.beam, ub, rows, cols)


def coordinates_from_matrices(shape, geometry: DetectorGeometry, D, S, k, beam=(0.0, 0.0, 1.0), ub=None,
                              rows=None, cols=None):
    """``pixel_coordinates`` from the matrices of one diffractometer
    position: D (detector arm rotation), S (sample rotation), k (1/A),
    beam (unit vector). jfview gets these from eco and has no diffractometer
    model of its own (the same formulas as jfview/geom.js)."""
    if rows is None or cols is None:
        rows, cols = np.indices(shape[-2:], dtype=float)
    v = geometry.pixel_vectors(shape, rows, cols)
    kout = v @ np.asarray(D, float).T
    kout /= np.linalg.norm(kout, axis=-1, keepdims=True)
    beam = np.asarray(beam if beam is not None else (0.0, 0.0, 1.0), float)
    q_lab = float(k) * (kout - beam)
    out = {"row": rows, "col": cols}
    out["tth"] = np.degrees(np.arccos(np.clip(kout @ beam, -1, 1)))
    # azimuth around the incoming beam (powder "cake"): 0 up, +90 towards lab x+
    out["azimuth"] = np.degrees(np.arctan2(kout[..., 0], kout[..., 1]))
    # the detector circles that would put the pixel on the arm's axis
    out["gamma"] = np.degrees(np.arctan2(kout[..., 0], kout[..., 2]))
    out["delta"] = np.degrees(np.arcsin(np.clip(kout[..., 1], -1, 1)))
    out["q"] = np.linalg.norm(q_lab, axis=-1)
    for i, c in enumerate("xyz"):
        out[f"q{c}_lab"] = q_lab[..., i]
    q_phi = q_lab @ np.asarray(S, float)  # S.T @ q for every pixel
    for i, c in enumerate("xyz"):
        out[f"q{c}"] = q_phi[..., i]
    if ub is not None:
        hkl = q_phi @ np.linalg.inv(np.asarray(ub, float)).T
        for i, c in enumerate("hkl"):
            out[c] = hkl[..., i]
    return out


# --- projections ---------------------------------------------------------------------------


@dataclass
class Projection:
    """Intensity binned onto one or two pixel coordinates.

    ``mean`` is the intensity per pixel in each bin (NaN where no pixel
    fell), ``sum`` the summed intensity, ``counts`` the number of pixels.
    """

    axes: tuple
    edges: tuple
    sum: np.ndarray
    counts: np.ndarray
    info: dict = field(default_factory=dict)

    @property
    def mean(self):
        with np.errstate(invalid="ignore", divide="ignore"):
            return np.where(self.counts > 0, self.sum / np.maximum(self.counts, 1), np.nan)

    @property
    def centers(self):
        return tuple(0.5 * (e[1:] + e[:-1]) for e in self.edges)

    def to_xarray(self):
        import xarray as xr

        return xr.DataArray(self.mean, coords={a: c for a, c in zip(self.axes, self.centers)},
                            dims=self.axes, attrs=dict(self.info))

    def plot(self, ax=None, log=False, **kw):
        import matplotlib.pyplot as plt

        if ax is None:
            _, ax = plt.subplots()
        if len(self.axes) == 1:
            ax.plot(self.centers[0], self.mean, **kw)
            ax.set_xlabel(LABELS.get(self.axes[0], self.axes[0]))
            ax.set_ylabel("intensity / pixel")
            if log:
                ax.set_yscale("log")
        else:
            from matplotlib.colors import LogNorm

            m = self.mean.T
            norm = LogNorm() if log else None
            ex = self.edges
            im = ax.pcolormesh(ex[0], ex[1], m, norm=norm, shading="flat", **kw)
            ax.set_xlabel(LABELS.get(self.axes[0], self.axes[0]))
            ax.set_ylabel(LABELS.get(self.axes[1], self.axes[1]))
            ax.figure.colorbar(im, ax=ax, label="intensity / pixel")
        title = self.info.get("title")
        if title:
            ax.set_title(title)
        return ax


def project(image, coords: dict, axes, bins=200, ranges=None, mask=None):
    """Bin ``image`` onto ``axes`` (one or two keys of ``coords``).

    bins    one number per axis (or one for all) or explicit edges
    ranges  (lo, hi) per axis, default the span of the valid pixels
    mask    bool array, True = use the pixel (e.g. a ``Roi.mask``)
    """
    if isinstance(axes, str):
        axes = (axes,)
    axes = tuple(axes)
    if not 1 <= len(axes) <= 2:
        raise ValueError("one or two axes")
    missing = [a for a in axes if a not in coords]
    if missing:
        hint = " (a crystal / UB is needed for h, k, l)" if set(missing) & set("hkl") else ""
        raise KeyError(f"no coordinate {missing}{hint}; available: {sorted(coords)}")
    image = np.asarray(image, float)
    valid = np.isfinite(image)
    if mask is not None:
        valid &= np.asarray(mask, bool)
    sample = [np.asarray(coords[a])[valid] for a in axes]
    w = image[valid]
    if np.ndim(bins) == 0:
        bins = [bins] * len(axes)
    elif len(axes) == 1 and np.ndim(bins) == 1 and len(bins) > 2:
        bins = [bins]  # explicit edges for the one axis
    if ranges is not None and np.ndim(ranges) == 1:
        ranges = [ranges]
    if ranges is None:
        ranges = [(float(np.min(s)), float(np.max(s))) if s.size else (0.0, 1.0) for s in sample]
    pts = np.stack(sample, -1) if sample[0].size else np.zeros((0, len(axes)))
    s, edges = np.histogramdd(pts, bins=bins, range=ranges, weights=w)
    c, _ = np.histogramdd(pts, bins=edges)
    return Projection(axes=axes, edges=tuple(edges), sum=s, counts=c)


# --- where the streams are -------------------------------------------------------------

# sf-daq's per-detector buffer configuration (sf_daq_broker tools/buffer_config.py
# writes it, sf_daq_buffer's sf-stream reads it): "streamvis_stream" is the PUB
# socket (all metadata, images reduced to "streamvis_rate") that streamvis
# subscribes to. "live_stream" next to it is the full-rate PUSH socket feeding
# DAP: one consumer only, never connect to that one. The DAP streamvis address
# is not known yet: docs/jungfrau_streams.md lists what is known and how to
# find it on the beamline; the rule then belongs in JungfrauLive.resolve().
SF_BUFFER_CONFIG = "/gpfs/photonics/swissfel/buffer/config/{jf_id}.json"


def detector_number(jf_id):
    """7 for JF07T32V02."""
    m = re.match(r"JF(\d+)T", jf_id or "")
    if not m:
        raise ValueError(f"not a JUNGFRAU name: {jf_id!r}")
    return int(m.group(1))


def streamvis_stream_address(jf_id, vis_host=None, config_template=None):
    """The ZMQ address of the single-shot streamvis stream of ``jf_id``.

    Read from the sf-daq buffer configuration (``streamvis_stream``). A bind
    address there (``tcp://*:9007``) gets ``vis_host``, the DAQ node, e.g.
    the host of ``Jungfrau.get_vis_url()``.
    """
    fn = Path((config_template or SF_BUFFER_CONFIG).format(jf_id=jf_id))
    addr = json.loads(fn.read_text())["streamvis_stream"]
    m = re.match(r"^(\w+)://([^:/]+):(\d+)$", addr)
    if m and m.group(2) in ("*", "0.0.0.0", "localhost", "127.0.0.1"):
        if not vis_host:
            raise ValueError(f"{fn} gives the bind address {addr}; the DAQ host is needed")
        addr = f"{m.group(1)}://{vis_host}:{m.group(3)}"
    return addr


# --- the eco side: jf.live ----------------------------------------------------------------


class JungfrauLive:
    """Live frames of one Jungfrau, with ROIs and reciprocal-space projections.

    Typical use::

        jf = rob.det_diff                      # any eco Jungfrau
        jf.live.connect("tcp://sf-daq-x:9010")    # the stream streamvis listens to
        jf.live.show()                         # one image, with the ROIs
        jf.live.select_roi("peak")             # draw it with the mouse
        jf.live.roi_values(n=50)               # sums over 50 new frames
        jf.live.rois_to_dap()                  # the same ROIs for DAP / the data files
        jf.live.add_region_roi("ring", tth=(20, 24), azimuth=(-30, 30))
        jf.live.pixel_mask("ring", crystal=rob.recspace.si)   # bool map in pixel space

        jf.live.set_geometry(distance=480, center=(520, 260))
        jf.live.project("tth", n=100).plot()
        jf.live.project("h", "l", crystal=rob.recspace.si, n=100).plot(log=True)

    ``angles`` and ``energy`` for the projections come from the crystal (its
    diffractometer readbacks and energy source), or are given explicitly.
    """

    # rois_to_dap() is the only path from jf.live to the detector's DAP
    # settings (only ROIs; it is only called on request: rois_to_dap() or the
    # viewer's "ROIs -> DAP" after a confirmation). False turns it off.
    allow_dap_write = True
    # rois_to_daq() changes what the DAQ stores (cropped ROIs instead of the
    # full image, from the next run); only called on request, False turns it off
    allow_daq_write = True

    def __init__(self, jungfrau=None, stream_address=None, settings_file=None, buffer_size=100,
                 block=10, interval=1.0):
        self._jf = jungfrau
        # how much of the stream to take: blocks of ``block`` consecutive frames
        # every ``interval`` s (see JFStreamReceiver); block=0: everything
        self.block = block
        self.interval = interval
        self.stream_address = stream_address  # explicit address, overrides "single"
        self.sources = {}  # more named streams, e.g. {"dap": "tcp://..."}
        self.source = None  # name or address connected to
        self.buffer_size = buffer_size
        self.receiver = None
        self.rois = {}
        self.geometry = DetectorGeometry()
        self._coord_cache = (None, None)
        self.settings_file = Path(settings_file) if settings_file else None
        self._load()

    # settings persistence (rois, geometry, address)
    def _load(self):
        if not (self.settings_file and self.settings_file.exists()):
            return
        try:
            d = json.loads(self.settings_file.read_text())
        except Exception:
            logger.exception(f"cannot read {self.settings_file}")
            return
        self.stream_address = self.stream_address or d.get("stream_address")
        self.sources = dict(d.get("sources", {}))
        self.rois = {}
        for n, r in d.get("rois", {}).items():
            try:
                self.rois[n] = roi_from_spec(n, r)
            except Exception:
                logger.exception(f"ROI {n!r} in {self.settings_file} not understood: {r!r}")
        if "geometry" in d:
            g = d["geometry"]
            self.geometry = DetectorGeometry(**{k: tuple(v) if isinstance(v, list) else v for k, v in g.items()})

    def save(self):
        """Store address, ROIs and geometry (done after every change)."""
        if not self.settings_file:
            return
        d = {
            "stream_address": self.stream_address,
            "sources": self.sources,
            "rois": {n: roi_spec(r) for n, r in self.rois.items()},
            "geometry": self.geometry.to_dict(),
        }
        try:
            from eco.utilities.datafiles import open_group_writable

            with open_group_writable(self.settings_file) as f:
                f.write(json.dumps(d, indent=2))
        except Exception:
            logger.exception(f"cannot write {self.settings_file}")

    # stream
    def resolve(self, source=None):
        """ZMQ address for ``source``: a name in ``sources``, "single" (the
        stream streamvis shows), or an address. Default: the address given
        before (``stream_address``), else "single"."""
        if source is None:
            source = self.stream_address or "single"
        if "://" in source:
            return source
        if source in self.sources:
            return self.sources[source]
        if source == "single":
            jf_id = getattr(self._jf, "jf_id", None)
            if jf_id is None:
                raise ValueError("not attached to a Jungfrau: connect('tcp://<host>:<port>')")
            vis_host = None
            try:
                vis_host = self._jf.get_vis_url().split(":")[0]
            except Exception:
                logger.exception("cannot get the streamvis host from the broker")
            try:
                return streamvis_stream_address(jf_id, vis_host)
            except (OSError, KeyError, ValueError) as e:
                if vis_host:
                    # the buffer config is not readable everywhere; sf-daq's
                    # convention (9000 + JF number on the streamvis host) was
                    # confirmed for JF01/03/04 on sf-daq-12 (PUB sockets)
                    addr = f"tcp://{vis_host}:{9000 + detector_number(jf_id)}"
                    logger.info(f"{SF_BUFFER_CONFIG.format(jf_id=jf_id)} not readable ({e}); using {addr}")
                    return addr
                raise ValueError(
                    f"no streamvis stream address for {jf_id} ({e}). Give it once: "
                    f"connect('tcp://<host>:<port>'), it is 'streamvis_stream' in "
                    f"{SF_BUFFER_CONFIG.format(jf_id=jf_id)}") from e
        raise ValueError(f"unknown source {source!r}: 'single', an address, or one of {list(self.sources)} "
                         f"(add with add_source(name, address))")

    def add_source(self, name, address):
        """Name another stream, e.g. ``add_source("dap", "tcp://...")``, then ``connect("dap")``."""
        self.sources[name] = address
        self.save()

    def connect(self, source=None, buffer_size=None, block=None, interval=None):
        """Subscribe in the background to ``source``: "single" (default, the
        stream of the single-shot streamvis, from the sf-daq buffer config),
        a name added with ``add_source``, or ``tcp://host:port`` (kept as the
        default from then on).

        By default only ``block`` (10) consecutive frames every ``interval``
        (1) s leave the DAQ node; ``block=0`` takes the full stream (50-100
        frames/s of ~3 MB for 1.5M: only on the beamline network, and only
        when needed). ``block``/``interval`` given here become the defaults."""
        if block is not None or interval is not None:
            self.set_block(block, interval)
        if source and "://" in source:
            self.stream_address = source
            self.save()
        address = self.resolve(source)
        if self.receiver is not None:
            if self.receiver.address == address and self.receiver.running:
                return self
            self.receiver.stop()
        self.source = source or self.stream_address or "single"
        self.receiver = JFStreamReceiver(address, buffer_size or self.buffer_size,
                                         block=self.block, interval=self.interval).start()
        return self

    def set_block(self, block=None, interval=None):
        """Blocks of ``block`` consecutive frames (1, 10, 100, 1000; 0: the
        full stream) every ``interval`` s; applies to a running receiver
        from its next block. ``frames(n)``/``image(n)`` wait for n frames,
        so with blocks of 10 every second ``image(n=100)`` takes ~10 s; use
        ``set_block(100)`` for one 100-frame average per interval."""
        if block is not None:
            self.block = int(block)
        if interval is not None:
            self.interval = float(interval)
        if self.receiver is not None:
            self.receiver.set_block(block, interval)
        return self

    def disconnect(self):
        if self.receiver is not None:
            self.receiver.stop()

    @property
    def status(self):
        r = self.receiver
        if r is None:
            return f"not connected ({self.stream_address or 'single'})"
        md = r.latest(1)
        last = md[0][0] if md else {}
        return (f"{r.state} from {r.address} ({r.mode}): {r.n_received} frames, {r.rate:.1f} Hz"
                + (f", last pulse_id {last.get('pulse_id')}, shape {last.get('shape')}" if last else ""))

    def _ensure(self):
        if self.receiver is None or not self.receiver.running:
            self.connect()

    def frames(self, n=1, new=True, timeout=10.0):
        """``n`` processed frames (keV, geometry, mask), new ones by default."""
        self._ensure()
        raw = self.receiver.wait_new(n, timeout) if new else self.receiver.latest(n)
        if not raw:
            raise RuntimeError(f"no frame received yet ({self.status})")
        return self.receiver.process(raw)

    def metadata(self, n=1):
        self._ensure()
        return [md for md, _ in self.receiver.latest(n)]

    def image(self, n=1, new=True, timeout=10.0):
        """Mean of ``n`` processed frames."""
        f = self.frames(n, new, timeout)
        if len(f) == 1:
            return f[0]
        with np.errstate(invalid="ignore"), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)  # masked pixels: all NaN
            return np.nanmean(np.stack(f), axis=0)

    # ROIs
    def add_roi(self, name, x1, x2, y1, y2):
        self.rois[name] = Roi(x1, x2, y1, y2, name=name)
        self.save()
        return self.rois[name]

    def add_region_roi(self, name, tth=None, azimuth=None, gamma=None, delta=None, q=None, **other):
        """ROI as ranges of pixel coordinates instead of a rectangle, each a
        (lo, hi) pair; any of ``COORDINATES`` can be used (h, k, l need a
        crystal when evaluated)::

            jf.live.add_region_roi("ring", tth=(20, 24))                 # 2theta ring
            jf.live.add_region_roi("sector", q=(2.1, 2.3), azimuth=(150, -150))  # wraps through 180
            jf.live.add_region_roi("spot", gamma=(10, 14), delta=(2, 5))

        Which pixels it covers follows the diffractometer: see ``pixel_mask``."""
        ranges = {a: r for a, r in dict(tth=tth, azimuth=azimuth, gamma=gamma, delta=delta, q=q, **other).items()
                  if r is not None}
        unknown = set(ranges) - set(COORDINATES)
        if unknown:
            raise ValueError(f"unknown coordinate(s) {sorted(unknown)}; available: {list(COORDINATES)}")
        self.rois[name] = RegionRoi(ranges, name=name)
        self.save()
        return self.rois[name]

    def remove_roi(self, name):
        self.rois.pop(name)
        self.save()

    def pixel_mask(self, names=None, shape=None, crystal=None, angles=None, energy=None, ub=None):
        """Boolean map in the original pixel space (True = in the ROI) of the
        ROI ``names`` (one name or several: their union; default all).
        Rectangles need only the shape; region ROIs (``add_region_roi``,
        or drawn in the viewer's angular map) need the position: a crystal,
        or angles + energy, else the coordinates computed last are used.

            m = jf.live.pixel_mask("ring", crystal=rob.recspace.si)
            np.save("ring_mask.npy", m)
        """
        names = list(self.rois) if names is None else [names] if isinstance(names, str) else list(names)
        if shape is None:
            shape = self._shape()
        shape = tuple(shape)[-2:]
        m = np.zeros(shape, bool)
        coords = None
        for n in names:
            r = self.rois[n]
            if isinstance(r, RegionRoi):
                if coords is None:
                    coords = self._coords_or_last(shape, crystal, angles, energy, ub)
                m |= r.mask(coords)
            else:
                m |= r.mask(shape)
        return m

    def region_to_rect(self, name, new_name=None, margin=0, shape=None, crystal=None, angles=None, energy=None,
                       ub=None):
        """Store the rectangle enclosing all pixels the region ROI ``name``
        selects at this position (``RegionRoi.bbox``) as an ordinary ROI
        ``new_name`` (default "<name>_box"; ``new_name=name`` replaces the
        region), e.g. for DAP. ``margin``: pixels added on every side."""
        r = self.rois[name]
        if not isinstance(r, RegionRoi):
            raise ValueError(f"{name!r} is a rectangle already")
        m = self.pixel_mask(name, shape, crystal, angles, energy, ub)
        box = RegionRoi(r.ranges, name)
        box._mask = m
        new_name = new_name or f"{name}_box"
        rect = box.bbox(margin, name=new_name)
        if rect is None:
            raise ValueError(f"{name!r} selects no pixel at this position")
        self.rois[new_name] = rect
        self.save()
        return rect

    def _known_shape(self):
        """Image shape from the last frame or coordinates, without connecting; None if unknown."""
        r = self.receiver
        if r is not None:
            md = r.latest(1)
            if md and md[0][1] is not None:
                try:
                    return tuple(self.receiver.process(md)[0].shape)
                except Exception:
                    pass
        c = self._coord_cache[1]
        return tuple(np.shape(c["row"])) if c is not None else None

    def _shape(self):
        key, c = self._coord_cache
        if self.receiver is None and c is not None:
            return np.shape(c["row"])
        return self.image(1, new=False).shape

    def _coords_or_last(self, shape, crystal=None, angles=None, energy=None, ub=None):
        if crystal is None and (angles is None or energy is None):
            key, c = self._coord_cache
            if c is not None and np.shape(c["row"]) == tuple(shape) and (ub is None or "h" in c):
                return c
            raise ValueError("region ROIs depend on the position: give a crystal, or angles and energy")
        return self.coordinates(shape, crystal, angles, energy, ub)

    def _bound_rois(self, shape, crystal=None, angles=None, energy=None, ub=None):
        """jf.live's ROIs, region ROIs bound to the coordinates for ``shape``."""
        regions = [r for r in self.rois.values() if isinstance(r, RegionRoi)]
        if regions:
            coords = self._coords_or_last(shape, crystal, angles, energy, ub)
            key = self._coord_cache[0]
            for r in regions:
                if r.bound_key != key:
                    r.bind(coords, key)
        return self.rois

    def roi_values(self, n=1, what="sum", new=True, timeout=10.0, per_frame=False,
                   crystal=None, angles=None, energy=None, ub=None):
        """{roi name: value} of the mean of ``n`` frames (or per frame:
        ``per_frame=True`` gives arrays of n values). ``what``: sum, mean,
        projection_x, projection_y (the last two: rectangles only). Region
        ROIs use the position from ``crystal`` / ``angles`` + ``energy``
        (else the coordinates computed last)."""
        if not self.rois:
            raise ValueError("no ROIs yet: add_roi(...) or select_roi(...)")
        if what in ("projection_x", "projection_y"):
            regions = [n for n, r in self.rois.items() if isinstance(r, RegionRoi)]
            if regions:
                raise ValueError(f"{what} needs rectangles; region ROIs: {regions}")
        if per_frame:
            fr = self.frames(n, new, timeout)
            rois = self._bound_rois(np.shape(fr[0]), crystal, angles, energy, ub)
            return {k: np.array([getattr(r, what)(f) for f in fr]) for k, r in rois.items()}
        img = self.image(n, new, timeout)
        rois = self._bound_rois(img.shape, crystal, angles, energy, ub)
        return {k: getattr(r, what)(img) for k, r in rois.items()}

    def _rect_rois(self, names, rois, regions, margin, crystal, angles, energy, ub, target):
        """{name: [x1, x2, y1, y2]} for a target that takes rectangles only:
        region ROIs left out (``regions="skip"``) or as the rectangle
        enclosing their pixels at this position (``"bbox"``)."""
        if rois is None:
            names = names or list(self.rois)
            rois = {n: self.rois[n] for n in names}
        if regions not in ("skip", "bbox"):
            raise ValueError(f"regions: 'skip' or 'bbox', not {regions!r}")
        as_box, regions = regions == "bbox", [n for n, r in rois.items() if isinstance(r, (RegionRoi, dict))]
        if regions and as_box:
            boxed = {}
            for n in regions:
                r = rois[n] if isinstance(rois[n], RegionRoi) else roi_from_spec(n, rois[n])
                tmp = RegionRoi(r.ranges, n)
                tmp._mask = r.mask(self._coords_or_last(self._shape(), crystal, angles, energy, ub))
                b = tmp.bbox(margin)
                if b is None:
                    raise ValueError(f"region ROI {n!r} selects no pixel at this position")
                boxed[n] = b
            rois = {n: boxed.get(n, r) for n, r in rois.items()}
            regions = []
        if regions:
            logger.warning(f"region ROIs {regions} not sent to {target} (rectangles only; regions='bbox' "
                           f"sends their enclosing rectangles)")
            rois = {n: r for n, r in rois.items() if n not in regions}
            if not rois:
                raise ValueError(f"{target} takes rectangles only; {regions} are region ROIs "
                                 f"(regions='bbox' sends the rectangles enclosing them)")
        return {n: [int(v) for v in (r.as_dap() if isinstance(r, Roi) else r)] for n, r in rois.items()}

    def rois_to_dap(self, names=None, rois=None, regions="skip", margin=0, crystal=None, angles=None, energy=None,
                    ub=None):
        """Use these ROIs in DAP (roi_intensities, data_online_processing_roiN),
        in this order; DAP's other settings are kept (read fresh first).

        ``rois``: {name: (x1, x2, y1, y2)} instead of jf.live's own (the
        viewer's "ROIs -> DAP" passes its ROIs). DAP only takes rectangles:
        region ROIs are left out (``regions="skip"``) or sent as the
        rectangle enclosing their pixels at this position (``regions="bbox"``,
        ``margin`` pixels wider; position from ``crystal`` or ``angles`` +
        ``energy``, else the coordinates computed last). Changes the DAP settings of
        the running detector, so it is refused unless
        ``JungfrauLive.allow_dap_write`` is set to False (default True)."""
        if not self.allow_dap_write:
            raise PermissionError(
                "DAP writes from jf.live are switched off here (JungfrauLive.allow_dap_write = False); "
                "set it to True to copy these ROIs to DAP (or use jf.set_dap_rois directly).")
        if self._jf is None:
            raise RuntimeError("not attached to a Jungfrau")
        rois = self._rect_rois(names, rois, regions, margin, crystal, angles, energy, ub, "DAP")
        params = self._jf.get_dap_settings(force=True)
        if not params:
            raise RuntimeError(f"could not read the DAP settings of {self._name()} (broker)")
        params = dict(params)
        for i, key in enumerate(("roi_x1", "roi_x2", "roi_y1", "roi_y2")):
            params[key] = [r[i] for r in rois.values()]
        if not self._jf.set_dap_settings(params):
            raise RuntimeError(f"the broker did not accept the DAP settings of {self._name()}")
        return {i: n for i, n in enumerate(rois)}

    # DAQ (data storage): sf-daq's "roi" in the detector's run parameters
    def _daq_config(self):
        cfg = getattr(self._jf, "config_daq", None)
        if cfg is None or not hasattr(cfg, "storage_rois"):
            raise RuntimeError(f"{self._name()} has no DAQ configuration (config_daq.storage_rois) here")
        return cfg

    def daq_status(self):
        """What the DAQ will store for this detector: its ROIs ({name:
        [x1, x2, y1, y2]}, jf.live order) and the settings they depend on,
        with ``problems`` (why storage ROIs would not apply as drawn here)."""
        cfg = self._daq_config()

        def get(name, default=None):
            try:
                return getattr(cfg, name).get_current_value()
            except Exception:
                return default

        st = {"rois": {n: [r[2], r[3], r[0], r[1]] for n, r in (get("storage_rois") or {}).items()},
              "adc_to_energy": get("convert_adc_to_energy"), "geometry": get("apply_tile_geometry"),
              "downsample": get("downsample"), "keep_raw_data": get("keep_raw_data")}
        problems = []
        if st["adc_to_energy"] is not True:
            problems.append("convert_adc_to_energy is off: sf-daq applies ROIs only to converted data")
        if st["geometry"] is not True:
            problems.append("apply_tile_geometry is off: the stored image is not the geometry-corrected one "
                            "shown here, so the pixel coordinates differ")
        if st["downsample"] not in (None, [1, 1], (1, 1)):
            problems.append(f"downsample {st['downsample']}: jungfrau_utils does not do ROIs with downsampling")
        st["problems"] = problems
        return st

    def daq_rois(self):
        """The ROIs the DAQ stores now: {name: [x1, x2, y1, y2]} (only reads)."""
        return self.daq_status()["rois"]

    def rois_to_daq(self, names=None, rois=None, regions="skip", margin=0, crystal=None, angles=None, energy=None,
                    ub=None, force=False, shape=None):
        """Store only these ROIs from now on: sf-daq's "roi" for this
        detector (``jf.config_daq.storage_rois``). From the next run the data
        file holds one cropped dataset per ROI, ``data/<JF>:ROI_<name>/data``
        (with its pixel mask and position in ``meta``), and **no full image**
        (the raw file is removed too unless ``keep_raw_data``).
        ``rois={}`` with ``names=[]`` stores full images again.

        Rectangles only (``regions`` as in ``rois_to_dap``). The coordinates
        are those of jf.live's geometry-corrected images, so the DAQ needs
        adc_to_energy and geometry on and no downsampling; otherwise it is
        refused (``force=True`` writes anyway). ``shape``: the image shape
        (default: from the last frame); jungfrau_utils refuses ROIs reaching
        the last row / column, so they are clipped by one. Refused also with
        ``JungfrauLive.allow_daq_write = False``."""
        if not self.allow_daq_write:
            raise PermissionError("DAQ ROI writes from jf.live are switched off here "
                                  "(JungfrauLive.allow_daq_write = False)")
        cfg = self._daq_config()
        if names == [] and not rois:
            cfg.storage_rois.set_target_value({}).wait()
            return {}
        rects = self._rect_rois(names, rois, regions, margin, crystal, angles, energy, ub, "the DAQ")
        bad = [n for n in rects if not n or any(c in n for c in "/ ")]
        if bad:
            raise ValueError(f"ROI names {bad} cannot be HDF5 dataset names (ROI_<name>)")
        st = self.daq_status()
        if st["problems"] and not force:
            raise ValueError("the DAQ would not store these ROIs as drawn: " + "; ".join(st["problems"])
                             + " (force=True writes anyway)")
        shape = tuple(shape)[-2:] if shape is not None else self._known_shape()
        if shape is None:
            logger.warning("image shape unknown: DAQ ROIs not checked against the image edge "
                           "(jungfrau_utils refuses y2 >= rows or x2 >= columns)")
        out = {}
        for n, (x1, x2, y1, y2) in rects.items():
            if shape is not None:
                # jungfrau_utils refuses y2 / x2 reaching the image edge (>=, not >)
                if y2 >= shape[0] or x2 >= shape[1]:
                    logger.warning(f"DAQ ROI {n}: clipped to {shape[0] - 1} rows / {shape[1] - 1} columns "
                                   f"(jungfrau_utils needs y2 < {shape[0]}, x2 < {shape[1]})")
                y2, x2 = min(y2, shape[0] - 1), min(x2, shape[1] - 1)
            out[n] = [y1, y2, x1, x2]  # sf-daq / jungfrau_utils order: rows first
        cfg.storage_rois.set_target_value(out).wait()
        return {n: [r[2], r[3], r[0], r[1]] for n, r in out.items()}

    def dap_rois(self, fresh=True):
        """The ROIs DAP uses now: [[x1, x2, y1, y2], ...] (only reads)."""
        if self._jf is None:
            raise RuntimeError("not attached to a Jungfrau")
        d = self._jf.get_dap_settings(force=fresh) or {}
        return [[int(v) for v in r] for r in zip(d.get("roi_x1", []), d.get("roi_x2", []),
                                                  d.get("roi_y1", []), d.get("roi_y2", []))]

    def rois_from_dap(self):
        """The ROIs DAP uses now, as dap0, dap1, ..."""
        for i, r in enumerate(self.dap_rois(fresh=False)):
            self.rois[f"dap{i}"] = Roi(*r, name=f"dap{i}")
        self.save()
        return dict(self.rois)

    # display
    def show(self, image=None, n=1, ax=None, log=True, vmin=None, vmax=None, rois=True):
        """Image (default: mean of ``n`` new frames) with the ROIs drawn in."""
        import matplotlib.pyplot as plt
        from matplotlib.colors import LogNorm
        from matplotlib.patches import Rectangle

        if image is None:
            image = self.image(n)
        if ax is None:
            _, ax = plt.subplots(num=f"{self._name()} live", clear=True)
        finite = image[np.isfinite(image)]
        if log and finite.size and np.nanmax(finite) > 0:
            lo = vmin or max(np.nanpercentile(finite[finite > 0], 1) if (finite > 0).any() else 1e-3, 1e-3)
            norm = LogNorm(lo, vmax or np.nanmax(finite))
            im = ax.imshow(image, origin="lower", norm=norm, interpolation="nearest")
        else:
            im = ax.imshow(image, origin="lower", vmin=vmin, vmax=vmax, interpolation="nearest")
        if rois:
            for r in self.rois.values():
                if isinstance(r, RegionRoi):
                    if r.bound and r._mask.shape == np.shape(image):
                        ax.contour(r._mask.astype(float), levels=[0.5], colors="orange", linewidths=1)
                        rows, cols = np.nonzero(r._mask)
                        if rows.size:
                            ax.text(cols.min(), rows.max(), r.name, color="orange", va="bottom", fontsize=8)
                    continue
                ax.add_patch(Rectangle((r.x1 - 0.5, r.y1 - 0.5), r.x2 - r.x1, r.y2 - r.y1,
                                       fill=False, ec="r", lw=1))
                ax.text(r.x1, r.y2, r.name, color="r", va="bottom", fontsize=8)
        ax.set_xlabel("column")
        ax.set_ylabel("row")
        ax.figure.colorbar(im, ax=ax, label="keV" if self.receiver and self.receiver.processor.handler else "")
        return ax

    def select_roi(self, name="roi", image=None, n=1):
        """Draw a rectangle with the mouse, then close the window (or press
        Enter): it is stored as ROI ``name``."""
        import matplotlib.pyplot as plt
        from matplotlib.widgets import RectangleSelector

        ax = self.show(image=image, n=n)
        ax.set_title(f"drag a rectangle for ROI {name!r}, then close the window or press Enter")
        box = {}

        def on_select(e_press, e_release):
            box["xy"] = (e_press.xdata, e_release.xdata, e_press.ydata, e_release.ydata)

        sel = RectangleSelector(ax, on_select, useblit=True, interactive=True, button=[1])
        done = threading.Event()
        ax.figure.canvas.mpl_connect("close_event", lambda e: done.set())
        ax.figure.canvas.mpl_connect("key_press_event", lambda e: e.key == "enter" and done.set())
        plt.show(block=False)
        while not done.is_set() and plt.fignum_exists(ax.figure.number):
            plt.pause(0.1)
        sel.set_active(False)
        if "xy" not in box:
            print("no rectangle drawn, nothing stored")
            return None
        x1, x2, y1, y2 = box["xy"]
        (x1, x2), (y1, y2) = sorted((x1, x2)), sorted((y1, y2))
        # pixel i covers i-0.5..i+0.5; x2/y2 are exclusive
        roi = self.add_roi(name, np.floor(x1 + 0.5), np.floor(x2 + 0.5) + 1, np.floor(y1 + 0.5), np.floor(y2 + 0.5) + 1)
        print(f"stored {roi}")
        return roi

    def watch(self, interval=1.0, n=1, log=True):
        """Image updated every ``interval`` s until the window is closed."""
        import matplotlib.pyplot as plt

        ax = self.show(n=n, log=log)
        while plt.fignum_exists(ax.figure.number):
            plt.pause(interval)
            try:
                img = self.image(n, new=True, timeout=max(2 * interval, 5))
            except TimeoutError:
                ax.set_title(self.status)
                continue
            ax.images[0].set_data(img)
            ax.set_title(self.status)

    # geometry and projections
    def set_geometry(self, distance=None, center=None, pixel_size=None, fast_axis=None, slow_axis=None):
        """Detector distance (mm), beam centre (col, row), pixel size (mm)
        and the lab directions of columns/rows at detector circles 0."""
        g = self.geometry
        self.geometry = DetectorGeometry(
            distance=g.distance if distance is None else float(distance),
            center=g.center if center is None else tuple(float(c) for c in center),
            pixel_size=g.pixel_size if pixel_size is None else float(pixel_size),
            fast_axis=g.fast_axis if fast_axis is None else tuple(fast_axis),
            slow_axis=g.slow_axis if slow_axis is None else tuple(slow_axis),
        )
        self._coord_cache = (None, None)
        self.save()
        return self.geometry

    def coordinates(self, shape=None, crystal=None, angles=None, energy=None, ub=None):
        """Pixel coordinates (dict of arrays, see ``COORDINATES``).

        crystal  a recspace crystal (``rob.recspace.si``): gives UB, the
                 current diffractometer angles and the energy, unless
                 ``angles`` / ``energy`` / ``ub`` are given
        """
        if shape is None:
            shape = self.image(1, new=False).shape
        if crystal is not None:
            if ub is None:
                ub = crystal._ub()
            if energy is None:
                energy = crystal.get_energy()
            if angles is None:
                angles = crystal._angles()
        if angles is None or energy is None:
            raise ValueError("angles and energy are needed (or a recspace crystal)")
        key = (tuple(shape), json.dumps(self.geometry.to_dict()), tuple(sorted(angles.items())), float(energy),
               None if ub is None else np.asarray(ub).tobytes())
        if self._coord_cache[0] == key:
            return self._coord_cache[1]
        c = pixel_coordinates(shape, self.geometry, angles, energy, ub)
        self._coord_cache = (key, c)
        return c

    def project(self, *axes, n=1, image=None, crystal=None, angles=None, energy=None, ub=None,
                bins=200, ranges=None, roi=None, new=True):
        """Bin an image (default: mean of ``n`` new frames) onto one or two
        coordinates, e.g. ``project("q")``, ``project("tth", "azimuth")``,
        ``project("h", "k", crystal=rob.recspace.si)``. ``roi``: name(s)
        of ROIs to restrict to."""
        if not axes:
            axes = ("q",)
        if image is None:
            image = self.image(n, new=new)
        coords = self.coordinates(np.shape(image), crystal, angles, energy, ub)
        mask = None
        if roi is not None:
            mask = self.pixel_mask(roi, np.shape(image), crystal, angles, energy, ub)
        p = project(image, coords, axes, bins=bins, ranges=ranges, mask=mask)
        p.info.update(title=f"{self._name()}: {' vs '.join(axes)}" + (f" in {roi}" if roi else ""),
                      geometry=self.geometry.to_dict(), n_frames=n)
        return p

    def roi_center(self, name, crystal=None, angles=None, energy=None, ub=None):
        """Intensity-weighted mean coordinates (tth, q, h, k, l, ...) of a ROI
        in the current image: where a peak in the ROI sits in reciprocal space."""
        img = self.image(1)
        coords = self.coordinates(img.shape, crystal, angles, energy, ub)
        m = self.pixel_mask(name, img.shape, crystal, angles, energy, ub)
        w = np.clip(np.nan_to_num(img[m]), 0, None)
        if w.sum() == 0:
            raise ValueError(f"no intensity in {self.rois[name]}")
        return {k: float((np.asarray(v)[m] * w).sum() / w.sum()) for k, v in coords.items()}

    # the optional browser playground (eco.jfview)
    def viewer(self, crystal=None, open_browser=True, **kwargs):
        """Browser playground for this detector's live data in reciprocal
        space (eco.jfview, an optional add-on loaded only here): detector
        image, gamma/delta and polar maps, 3D Ewald-sphere patches building
        up as the diffractometer moves, cutting planes in h k l, ROI traces,
        pump-probe. Runs in its own process; returns the ``JFView``
        (``.url``, ``.counter()`` for scans, ``.history()``,
        ``.watch(delay=...)``, ``.stop()``)."""
        from eco.jfview.client import JFView

        return JFView(self, crystal=crystal, **kwargs).start(open_browser=open_browser)

    # display in eco
    def _name(self):
        return getattr(self._jf, "jf_id", None) or "jungfrau"

    def __repr__(self):
        rois = ", ".join(repr(r) for r in self.rois.values()) or "none"
        g = self.geometry
        return (f"<JungfrauLive {self._name()}: {self.status}\n  ROIs: {rois}\n"
                f"  geometry: distance {g.distance} mm, centre {g.center}, pixel {g.pixel_size} mm>")

