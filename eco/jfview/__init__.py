"""jfview: a browser playground for live JUNGFRAU data in reciprocal space.

An optional add-on: nothing in eco imports it; ``jf.live.viewer()`` (or
``eco.jfview.open_viewer``) loads it on demand. It needs numpy, pyzmq and
hklforge, plus a browser; three.js comes inlined from hklforge's own 3D page
(works offline).

What it shows (one page, panes can be switched on and off):

- **detector**: the live image (last frame, mean since the diffractometer
  last moved, laser on / off / on-off / (on-off)/off), colour maps and
  scales, hover readout of 2theta, azimuth, gamma/delta, |q| and h k l, ROIs
  drawn with the mouse (stored in ``jf.live``).
- **angular map**: every pixel ever seen at its detector angles, gamma vs
  delta (cartesian), polar (2theta radial, azimuth around) or cake.
- **3D**: each diffractometer position leaves its piece of the Ewald sphere
  in reciprocal space (q in the sample frame, or h k l index space), kept
  until reset, so a scan builds up a 3D map. Reciprocal lattice, the current
  Ewald sphere, unit cell, labels; surface or point rendering.
- **planes**: cutting planes in h k l (HK., H.L, .KL, HH. or any two
  directions), dragged through 3D with the mouse or a slider, and the
  intensity in each plane as a 2D map.
- **ROI trace**: ROI sums per frame, laser on and off.

The geometry (pixel -> q -> h k l) is the Bernina diffractometer of
``recspace`` (hklforge): the server sends hklforge's detector and sample
rotation matrices and UB with every position, the page applies them to the
pixels (``geom.js``, checked against ``eco.detector.jungfrau_live``).

Usage::

    v = rob.det_diff.live.viewer(crystal=rob.recspace.si)   # opens the browser
    v.url, v.stop()

Without a beamline: ``python scripts/demo_jfview.py`` (simulated crystal,
detector stream and scans).
"""


def open_viewer(live, crystal=None, **kwargs):
    """Start the viewer for a ``JungfrauLive`` (see ``JFViewServer``)."""
    from .server import JFViewServer

    return JFViewServer(live, crystal=crystal, **kwargs).start()
