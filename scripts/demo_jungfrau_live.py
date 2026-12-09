"""jf.live without a beamline: a fake JF stream (the format streamvis reads)
with a Si (111) Bragg peak and a powder ring, received, cut with a ROI and
projected to 2theta/azimuth, |q| and h, k, l.

    python scripts/demo_jungfrau_live.py [out.png]

Needs numpy, pyzmq, hklforge and matplotlib; no EPICS, no jungfrau_utils.
"""

import json
import sys
import threading
import time
import types
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:  # the whole eco where it imports, else just the packages needed here
    import eco.detector  # noqa: F401
except Exception:
    for name in ("eco", "eco.detector"):
        pkg = types.ModuleType(name)
        pkg.__path__ = [str(ROOT / name.replace(".", "/"))]
        sys.modules[name] = pkg

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import zmq  # noqa: E402

from eco.detector.jungfrau_live import JungfrauLive, pixel_coordinates  # noqa: E402
from eco.utilities import recspace_calc as rc  # noqa: E402

ENERGY = 9000.0
SHAPE = (514, 1030)  # one geometry-corrected JUNGFRAU module


class Crystal:
    """Stands in for a recspace crystal (rob.recspace.si): UB, angles, energy."""

    def __init__(self):
        self.ub = rc.lattice_b(dict(a=5.431, b=5.431, c=5.431, alpha=90, beta=90, gamma=90))
        sol = rc.solve(self.ub, ENERGY, [1, 1, 1], dict(mu=0, gamma=0, chi=90))[0]
        self.angles = {n: sol[n] for n in rc.POSITION_ORDER}
        self.angles["eta"] += 0.02  # a little off the Bragg condition

    def _ub(self):
        return self.ub

    def _angles(self):
        return dict(self.angles)

    def get_energy(self):
        return ENERGY


def fake_detector(live, crystal, address, stop):
    """Frames as sf-daq sends them: json metadata, then the image bytes."""
    c = pixel_coordinates(SHAPE, live.geometry, crystal._angles(), ENERGY, crystal._ub())
    dh = np.sqrt((c["h"] - 1) ** 2 + (c["k"] - 1) ** 2 + (c["l"] - 1) ** 2)
    model = 3000 * np.exp(-((dh / 0.004) ** 2))
    model += 40 * np.exp(-(((c["tth"] - 23.5) / 0.15) ** 2))  # a powder ring
    model += 2
    model[:, 255:258] = np.nan  # a dead column
    rng = np.random.default_rng(0)
    ctx = zmq.Context.instance()
    sock = ctx.socket(zmq.PUB)
    sock.bind(address)
    pid = 0
    while not stop.is_set():
        pid += 10
        img = rng.poisson(np.nan_to_num(model)).astype(np.float32)
        img[np.isnan(model)] = np.nan
        meta = dict(type="float32", shape=list(SHAPE), pulse_id=pid, detector_name="DEMO")
        sock.send_multipart([json.dumps(meta).encode(), img.tobytes()])
        time.sleep(0.01)
    sock.close(0)


def main(out="jungfrau_live_demo.png"):
    live = JungfrauLive()  # on the beamline: rob.det_diff.live
    live.set_geometry(distance=300, center=(515, 257))
    si = Crystal()

    address = "tcp://127.0.0.1:19437"
    stop = threading.Event()
    threading.Thread(target=fake_detector, args=(live, si, address, stop), daemon=True).start()
    live.connect(address)

    img = live.image(n=20)  # mean of 20 new frames
    print(live.status)

    # ROI around the brightest spot (on the beamline: live.select_roi("peak"))
    r, col = np.unravel_index(np.nanargmax(img), img.shape)
    live.add_roi("peak", col - 40, col + 40, r - 40, r + 40)
    print(live.roi_values(n=10))
    centre = live.roi_center("peak", crystal=si)
    print("peak at h k l = {h:.4f} {k:.4f} {l:.4f}, 2theta {tth:.3f} deg, |q| {q:.4f} 1/A".format(**centre))

    fig, ax = plt.subplots(2, 2, figsize=(12, 8))
    live.show(image=img, ax=ax[0, 0])
    ax[0, 0].set_title("live image (mean of 20 frames) with ROI")
    live.project("tth", "azimuth", image=img, crystal=si, bins=(200, 120)).plot(ax=ax[0, 1], log=True)
    live.project("q", image=img, crystal=si, bins=300).plot(ax=ax[1, 0], log=True)
    p = live.project("h", "l", image=img, crystal=si, roi="peak", bins=80)
    p.plot(ax=ax[1, 1], log=True)
    ax[1, 1].set_title("(h, l) in ROI 'peak' around Si (111)")
    fig.tight_layout()
    fig.savefig(out, dpi=110)
    print(f"saved {out}")
    stop.set()
    live.disconnect()


if __name__ == "__main__":
    main(*sys.argv[1:])
