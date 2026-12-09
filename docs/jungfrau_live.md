# Live JUNGFRAU data: `jf.live`

Every eco `Jungfrau` (e.g. `rob.det_diff`) has a `live` object that receives
the detector's live frames from the same stream as
[streamvis](https://github.com/paulscherrerinstitute/streamvis) (sf-daq's
visualisation stream: ZMQ PUB, json metadata + raw image). Frames are
converted to keV, with geometry and pixel mask, the way streamvis does it
(`jungfrau_utils.JFDataHandler`). eco then adds ROIs and projections onto
reciprocal-space coordinates from `recspace`. Subscribing next to streamvis
does not disturb streamvis.

## Connecting

```python
jf = rob.det_diff
jf.live.connect()          # the single-shot streamvis stream, found by itself
jf.live                    # status: receiving, rate, last pulse_id, ROIs, geometry
img = jf.live.image(n=20)  # mean of the next 20 frames (numpy, keV)
```

Where the streams are (from sf_daq_broker / sf_daq_buffer; details and how
to find the missing ones: [jungfrau_streams](jungfrau_streams.md)):

- **single** (default): sf-stream's PUB socket for streamvis, all metadata
  but images reduced to `streamvis_rate`. Its address is `streamvis_stream`
  in sf-daq's buffer config `/gpfs/photonics/swissfel/buffer/config/<JF id>.json`;
  a bind address there (`tcp://*:port`) gets the DAQ host of the streamvis
  page (`jf.visulization_url`, `sf-daq-<daq>:<5000 + JF number>`). Where
  that file is not readable, the port is `9000 + JF number` on the same
  host (checked 2026-12-09: JF01, JF03, JF04 on `sf-daq-12:9001/9003/9004`,
  all PUB). Any number of subscribers is fine; they do not count against
  the browser-connection limit of the streamvis page.
- **dap**: the DAP streamvis, fed by the DAP workers, which get every frame.
  Its address is not in any repository readable from here (dap lives on
  gitlab.psi.ch); once known: `jf.live.add_source("dap", "tcp://host:port")`,
  then `jf.live.connect("dap")`.
- Never `live_stream` from the buffer config: that is the full-rate PUSH
  socket feeding DAP, and a second consumer would take frames away from DAP.

`connect("tcp://host:port")` uses any address and keeps it as the default.

Away from the beamline network, through an `ssh -D` SOCKS forward to a
console (e.g. `DynamicForward 8787`), set `ECO_JF_SOCKS_PROXY=127.0.0.1:8787`
before connecting; the receiver (and the jfview server process) then
connect through it. A 1.5M stream at ~5 Hz is ~15 MB/s through the tunnel.
The address, named sources, ROIs and geometry are stored in
`eco_cnf_bernina/reference_values/jf_live_<JF id>.json`.

## ROIs

```python
jf.live.show()                       # image with the ROIs
jf.live.select_roi("peak")           # draw it with the mouse, close the window / Enter
jf.live.add_roi("bg", 100, 140, 20, 60)   # x1, x2, y1, y2 (columns, rows), as DAP
jf.live.roi_values(n=50)             # {name: sum} of the mean of 50 new frames
jf.live.roi_values(n=50, per_frame=True, what="mean")
jf.live.allow_dap_write = True       # off by default: jf.live never changes DAP otherwise
jf.live.rois_to_dap()                # same ROIs in DAP online processing (roi_intensities)
jf.live.rois_from_dap()              # the other way around
jf.live.watch()                      # updating image until the window is closed
```

## Geometry and projections

```python
jf.live.set_geometry(distance=300, center=(515, 257))   # mm; (column, row) of the arm direction
si = rob.recspace.si                                     # any recspace crystal (UB)

jf.live.project("tth", "azimuth").plot(log=True)         # cake
jf.live.project("q", n=100).plot()                       # |q| profile
jf.live.project("h", "l", crystal=si, roi="peak").plot(log=True)
jf.live.roi_center("peak", crystal=si)                   # intensity-weighted h, k, l, 2theta, q of the ROI
c = jf.live.coordinates(crystal=si)                      # per-pixel arrays: tth, azimuth, q, q*_lab, qx/qy/qz, h, k, l
```

With a crystal, the diffractometer angles (its readbacks) and the energy come
from the crystal's recspace; without one, give `angles=dict(delta=.., gamma=..,
eta=.., ...)` and `energy=` (eV). `project(..., image=array)` works on any
image, also from files. A `Projection` has `.mean` (per pixel), `.sum`,
`.counts`, `.centers`, `.plot()` and `.to_xarray()`.

Conventions (as in `recspace`): lab z+ along the beam, y+ up, x+ to the left
looking downstream. At detector circles 0 the face is perpendicular to the
beam at `distance`; the image columns run along `fast_axis` (default lab x-,
to the right seen from the sample) and the rows along `slow_axis` (default
y+). **Check these, and the centre, once with the direct beam and a known
reflection** (`roi_center` should give integer h, k, l).

![jf.live demo](images/jungfrau_live_demo.png)

`scripts/demo_jungfrau_live.py` runs all of this without a beamline, on a
fake stream with a Si (111) peak and a powder ring.
