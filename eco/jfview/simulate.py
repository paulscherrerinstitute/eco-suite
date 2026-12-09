"""A simulated diffraction beamline for jfview (and jf.live): no hardware.

``SimBeamline`` is a crystal on the Bernina diffractometer seen by a
JUNGFRAU-like detector:

- frames from the crystal's reciprocal lattice (fcc, Si-like by default:
  allowed reflections with structure factors, mosaic spread, weak diffuse
  scattering around the peaks), a powder ring of the sample holder, gaps
  between modules, background and Poisson noise;
- a pump-probe effect: every other frame "laser on", where the lattice
  expands a little and the peaks lose intensity (Debye-Waller), so on-off
  differences show dipoles at the Bragg peaks;
- published on a ZMQ PUB socket in the format sf-daq sends streamvis (json
  metadata starting with the frame number, then pulse_id, laser_on,
  detector_name; raw float32 image), so block subscriptions work as on the
  DAQ node;
- a scan program that moves the simulated circles (rocking curves through
  several reflections, detector moves) while it runs;
- the interface jfview reads from a recspace crystal: ``_angles()``,
  ``get_energy()``, ``_ub()``, ``name``.

Needs numpy, pyzmq, hklforge (and eco importable or the light setup of the
demo script).
"""

from __future__ import annotations

import json
import threading
import time

import numpy as np


def _rc():
    from eco.utilities import recspace_calc as rc

    return rc


def _rotation(axis, deg):
    a = np.asarray(axis, float) / np.linalg.norm(axis)
    t = np.radians(deg)
    K = np.array([[0, -a[2], a[1]], [a[2], 0, -a[0]], [-a[1], a[0], 0]])
    return np.eye(3) + np.sin(t) * K + (1 - np.cos(t)) * K @ K


class SimBeamline:
    name = "sim_si"

    def __init__(self, shape=(1030, 1030), energy=9000.0, cell=None, misorient=(1.2, -0.7, 0.4),
                 distance=120.0, center=None, mosaic=0.008, rate=20.0, address="tcp://127.0.0.1:0",
                 laser_expansion=0.004, seed=0):
        from eco.detector.jungfrau_live import DetectorGeometry

        rc = _rc()
        self.shape = tuple(shape)
        self.energy = float(energy)
        self.cell = cell or dict(a=5.431, b=5.431, c=5.431, alpha=90, beta=90, gamma=90)
        B = rc.lattice_b(self.cell)
        U = _rotation([1, 0, 0], misorient[0]) @ _rotation([0, 1, 0], misorient[1]) @ _rotation([0, 0, 1], misorient[2])
        self.ub = U @ B
        self.geometry = DetectorGeometry(distance=distance, center=center or (shape[1] / 2, shape[0] / 2))
        self.mosaic = mosaic
        self.rate = rate
        self.laser_expansion = laser_expansion
        self.angles = {n: 0.0 for n in rc.POSITION_ORDER}
        self.rng = np.random.default_rng(seed)
        self.address = address
        self.pulse_id = 10_000_000
        self.frame_no = 1_000_000
        self._cache = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.program = None
        self.step = 0
        self.mask = self._module_mask()

    # the crystal interface jfview reads
    def _angles(self):
        with self._lock:
            return dict(self.angles)

    def get_energy(self):
        return self.energy

    def _ub(self):
        return self.ub

    def move(self, **angles):
        with self._lock:
            self.angles.update({k: float(v) for k, v in angles.items()})

    # the detector
    def _module_mask(self):
        h, w = self.shape
        m = np.ones(self.shape, bool)
        for r in range(512, h - 1, 514):     # gaps between 514-row modules
            m[r: r + 2] = False
        for c in range(1024, w - 1, 1030):
            m[:, c: c + 6] = False
        m[:, w // 2 - 2: w // 2 + 2] = False  # a gap in the middle, as between chips
        m[h // 2 - 1: h // 2 + 1] = False
        return m

    def model(self, angles, laser):
        """Expected counts for one position, with or without the pump."""
        key = (tuple(round(angles[n], 6) for n in sorted(angles)), bool(laser))
        if key in self._cache:
            return self._cache[key]
        from eco.detector.jungfrau_live import pixel_coordinates

        c = pixel_coordinates(self.shape, self.geometry, angles, self.energy, self.ub)
        hkl = np.stack([c["h"], c["k"], c["l"]], -1)
        if laser:  # lattice expansion: the reflections move to smaller q
            hkl = hkl * (1 + self.laser_expansion)
        base = np.floor(hkl)
        peak = np.zeros(hkl.shape[:-1])
        for corner in np.ndindex(2, 2, 2):   # the 8 nodes around each pixel
            G = base + np.array(corner)
            h, k, l = G[..., 0], G[..., 1], G[..., 2]
            par = np.mod(h, 2)
            same = (np.mod(k, 2) == par) & (np.mod(l, 2) == par)
            even_ok = (par == 0) & (np.mod(h + k + l, 4) == 0)
            F2 = np.where(same & ((par == 1) | even_ok), np.where(par == 1, 32.0, 64.0), 0.0)
            F2[(h == 0) & (k == 0) & (l == 0)] = 0
            dq = (hkl - G) @ self.ub.T                       # distance to the node, 1/A
            d2 = (dq ** 2).sum(-1)
            qG = np.linalg.norm(G @ self.ub.T, axis=-1)
            dw = np.exp(-0.012 * qG ** 2 * (1.6 if laser else 1.0))   # Debye-Waller, more with the pump
            peak += F2 * dw * (60.0 * np.exp(-d2 / (2 * self.mosaic ** 2)) + 4e-4 / (d2 + 3e-4))
        ring = 25.0 * np.exp(-((c["q"] - 2.687) / 0.01) ** 2) + 12.0 * np.exp(-((c["q"] - 3.103) / 0.01) ** 2)
        lam = 0.4 + 0.3 * np.exp(-c["q"] / 2) + peak + ring
        lam = lam.astype(np.float32)
        lam[~self.mask] = np.nan
        if len(self._cache) > 64:
            self._cache.clear()
        self._cache[key] = lam
        return lam

    def frame(self, laser):
        lam = self.model(self._angles(), laser)
        img = self.rng.poisson(np.nan_to_num(lam)).astype(np.float32)
        img[~self.mask] = np.nan
        return img

    # the stream
    def start(self, program="default"):
        import zmq

        ctx = zmq.Context.instance()
        self.sock = ctx.socket(zmq.PUB)
        self.sock.setsockopt(zmq.LINGER, 0)
        if self.address.endswith(":0"):
            port = self.sock.bind_to_random_port(self.address.rsplit(":", 1)[0])
            self.address = f"{self.address.rsplit(':', 1)[0]}:{port}"
        else:
            self.sock.bind(self.address)
        threading.Thread(target=self._publish, name="sim-stream", daemon=True).start()
        if program:
            self.program = self.default_program() if program == "default" else program
            threading.Thread(target=self._run_program, name="sim-scan", daemon=True).start()
        return self

    def stop(self):
        self._stop.set()

    def _publish(self):
        while not self._stop.is_set():
            t0 = time.time()
            # pulse ids follow the clock (100 Hz, as SwissFEL's): the receiver
            # takes the frame rate from them, also when a frame takes longer
            # to compute than 1 / rate
            self.frame_no += 1
            self.pulse_id = max(self.pulse_id + 1, int(t0 * 100) - 177_000_000_000)
            laser = self.frame_no % 2 == 0
            img = self.frame(laser)
            # "frame" first, as sf-stream sends it: block subscriptions filter on that prefix
            md = dict(frame=self.frame_no, type="float32", shape=list(img.shape), pulse_id=self.pulse_id,
                      laser_on=bool(laser),
                      detector_name="SIM01", is_good_frame=1, htype="array-1.0")
            self.sock.send_multipart([json.dumps(md, separators=(",", ":")).encode(), img.tobytes()])
            self._stop.wait(max(0.0, 1 / self.rate - (time.time() - t0)))

    # scans
    def bragg(self, hkl, constraints=None):
        """Angles putting ``hkl`` in Bragg condition (first solution)."""
        rc = _rc()
        cons = constraints or dict(mu=0, gamma=0, chi=90)
        sol = rc.solve(self.ub, self.energy, list(hkl), cons)
        if not sol:
            raise ValueError(f"no solution for {hkl}")
        return {n: float(sol[0][n]) for n in rc.POSITION_ORDER}

    def default_program(self, dwell=1.0):
        """(angles, dwell) steps: rocking scans through a few reflections,
        then a detector sweep in gamma at one of them."""
        steps = []
        for hkl, cons in (((1, 1, 1), None), ((2, 2, 0), None), ((3, 1, 1), None), ((0, 0, 4), None),
                          ((1, 1, 3), dict(mu=0, gamma=8, chi=90))):
            try:
                a = self.bragg(hkl, cons)
            except Exception:
                continue
            for d in np.linspace(-0.6, 0.6, 13):
                steps.append(({**a, "eta": a["eta"] + d}, dwell, f"{hkl} eta {d:+.2f}"))
        a = self.bragg((2, 2, 0))
        for g in np.linspace(-12, 12, 9):
            steps.append(({**a, "gamma": g, "eta": a["eta"] + 0.05}, dwell, f"(2 2 0) gamma {g:+.0f}"))
        return steps

    def _run_program(self):
        while not self._stop.is_set():
            for i, (angles, dwell, label) in enumerate(self.program):
                if self._stop.is_set():
                    return
                self.step, self.label = i, label
                self.model(angles, False), self.model(angles, True)  # precompute before moving
                self.move(**angles)
                self._stop.wait(dwell)
