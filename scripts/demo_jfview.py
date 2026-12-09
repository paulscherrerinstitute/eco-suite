"""jfview without a beamline: a simulated Si crystal on the Bernina
diffractometer, a JUNGFRAU-like stream in sf-daq's format (laser on/off
alternating), and a scan program moving the circles. Opens the browser.

    python scripts/demo_jfview.py [--port 8765] [--no-browser] [--inprocess] [--host 0.0.0.0]

Ctrl-C ends it. Needs numpy, pyzmq, hklforge; no EPICS, no jungfrau_utils.
"""

import argparse
import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:  # the whole eco where it imports, else just the packages needed here
    import eco.detector  # noqa: F401
except Exception:
    for name in ("eco", "eco.detector", "eco.jfview"):
        pkg = types.ModuleType(name)
        pkg.__path__ = [str(ROOT / name.replace(".", "/"))]
        sys.modules[name] = pkg

from eco.detector.jungfrau_live import JungfrauLive  # noqa: E402
from eco.jfview.client import JFView  # noqa: E402
from eco.jfview.simulate import SimBeamline  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--inprocess", action="store_true", help="server in a thread instead of a subprocess")
    ap.add_argument("--duration", type=float, default=0, help="seconds, 0 = until Ctrl-C")
    a = ap.parse_args()

    sim = SimBeamline().start()
    live = JungfrauLive()                       # on the beamline: rob.det_diff.live
    live.geometry = sim.geometry
    live.add_roi("center", 470, 560, 470, 560)
    view = JFView(live, crystal=sim, address=sim.address, host=a.host, port=a.port, inprocess=a.inprocess, interval=0.2,
                  title="jfview demo (simulated Si)",
                  planes=[[[1, 1, 0], [0, 0, 1], [1, -1, 0], "HH L", 0], [[1, 0, 0], [0, 1, 0], [0, 0, 1], "H K", 0]])
    view.watch(step=lambda: sim.step)           # any eco adjustable works here, e.g. las.delay
    view.start(open_browser=not a.no_browser)
    print(f"jfview demo at {view.url}  (stream {sim.address})", flush=True)
    t0 = time.time()
    try:
        while not a.duration or time.time() - t0 < a.duration:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    view.stop()
    sim.stop()


if __name__ == "__main__":
    main()
