# Live JUNGFRAU data: `jf.live`

Every eco `Jungfrau` (e.g. `rob.det_diff`) has a `live` object that receives
the detector's live frames from the same stream as
[streamvis](https://github.com/paulscherrerinstitute/streamvis) (sf-daq's
visualisation stream: ZMQ PUB, json metadata + raw image). Frames are
converted to keV, with geometry and pixel mask, the way streamvis does it
(`jungfrau_utils.JFDataHandler`). eco then adds ROIs and projections onto
reciprocal-space coordinates from `recspace`. Subscribing next to streamvis
does not disturb streamvis, and by default only blocks of 10 consecutive
frames per second leave the DAQ node for `jf.live` (see *Stream load* below).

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
  all PUB). Subscribers do not count against the browser-connection limit
  of the streamvis page, but each costs the DAQ node what it takes (below).
- **dap**: the DAP streamvis cannot be subscribed: the DAP workers' PUB
  sockets connect to the streamvis host, whose SUB binds (`sf-daq/dap`,
  `worker.py`). DAP's results per frame (ROI sums, hits, ...) reach the bs
  world as `<JF id>:<key>` channels when `enable_bsread` is set in its
  settings. `add_source(name, address)` remains for any other stream.
- Never `live_stream` from the buffer config: that is the full-rate PUSH
  socket feeding DAP, and a second consumer would take frames away from DAP.

`connect("tcp://host:port")` uses any address and keeps it as the default.

Away from the beamline network, through an `ssh -D` SOCKS forward to a
console (e.g. `DynamicForward 8787`), set `ECO_JF_SOCKS_PROXY=127.0.0.1:8787`
before connecting; the receiver (and the jfview server process) then
connect through it. The tunnel carries ~15-30 MB/s, i.e. one 10-frame block
of a 1.5M detector per 1-1.5 s.

### Stream load: blocks of frames

```python
jf.live.connect()                  # default: 10 consecutive frames every 1 s
jf.live.set_block(100, interval=5) # one 100-frame block every 5 s (applies at once)
jf.live.set_block(0)               # the full stream (50-100 frames/s of ~3 MB)
```

Only the frames of a block leave the DAQ node (the subscription is a prefix of
their frame numbers, filtered by sf-stream's PUB socket), so the default costs
the DAQ node a fifth of a full subscriber at 50 Hz and builds no queue there.
`frames(n)`/`image(n)`/`roi_values(n)` wait for n frames, so with the default
`image(n=100)` takes ~10 s; `set_block(100)` gives one 100-frame average per
interval. Use `block=0` only on the beamline network and only while needed:
a subscriber that cannot keep up (a tunnel) makes sf-stream queue up to
~1000 frames for it. Details: [jungfrau_streams](jungfrau_streams.md).
The address, named sources, ROIs and geometry are stored in
`eco_cnf_bernina/reference_values/jf_live_<JF id>.json`.

## ROIs

```python
jf.live.show()                       # image with the ROIs
jf.live.select_roi("peak")           # draw it with the mouse, close the window / Enter
jf.live.add_roi("bg", 100, 140, 20, 60)   # x1, x2, y1, y2 (columns, rows), as DAP
jf.live.roi_values(n=50)             # {name: sum} of the mean of 50 new frames
jf.live.roi_values(n=50, per_frame=True, what="mean")
jf.live.allow_dap_write = False      # switches DAP writes off (default True; only rois_to_dap writes)
jf.live.rois_to_dap()                # same ROIs in DAP online processing (roi_intensities);
                                     # DAP's other settings are read fresh and kept
jf.live.dap_rois()                   # what DAP uses now: [[x1, x2, y1, y2], ...] (reads only)
jf.live.rois_from_dap()              # the other way around
jf.live.rois_to_daq(["peak"])        # data storage: from the next run only this crop is stored
                                     # (data/<JF>:ROI_peak/data, no full image); needs adc_to_energy and
                                     # geometry on, no downsampling (else refused; force=True)
jf.live.daq_rois()                   # what the DAQ stores now: {name: [x1, x2, y1, y2]}
jf.live.daq_status()                 # ... and the settings it depends on, with "problems"
jf.live.rois_to_daq([], {})          # full images again
jf.live.allow_daq_write = False      # switches DAQ ROI writes from jf.live off
jf.live.watch()                      # updating image until the window is closed
```

### Region ROIs: ranges in 2θ/azimuth, γ/δ, |q|

A ROI can also be a set of coordinate ranges instead of a rectangle: a
2θ/azimuth sector, a γ/δ box, a |q| ring, or ranges of any other pixel
coordinate (h, k, l with a crystal). Which pixels it covers follows the
diffractometer and the geometry. `pixel_mask` converts it to a boolean map
in the original pixel space:

```python
jf.live.add_region_roi("ring", tth=(20, 24))                           # whole 2θ ring
jf.live.add_region_roi("sector", q=(2.1, 2.3), azimuth=(150, -150))    # lo > hi wraps through ±180
jf.live.add_region_roi("spot", gamma=(10, 14), delta=(2, 5))           # γ/δ: the arm angles that point at a pixel
m = jf.live.pixel_mask("ring", crystal=si)          # bool array, image shape, True = in the ROI
m = jf.live.pixel_mask(["ring", "spot"], angles=dict(delta=30), energy=9000)   # union, explicit position
jf.live.roi_values(n=50, crystal=si)                # sums: rectangles and regions (at si's position)
jf.live.project("azimuth", crystal=si, roi="ring")  # projections restricted to a region
```

A pixel is in the region when every coordinate is in `[lo, hi)`; on
azimuth and γ a range with lo > hi wraps through ±180°. Without a crystal or
angles + energy, the coordinates computed last are used. In the viewer
(`jf.live.viewer()`), shift-drag in the angular map draws such a ROI
(see [jfview](jfview.md)).

DAP only takes rectangles. A region can be turned into the smallest rectangle
that holds all its pixels at the current position:

```python
jf.live.region_to_rect("spot")                       # stored as ROI "spot_box"
jf.live.region_to_rect("spot", "spot_box", margin=5, crystal=si)
jf.live.rois_to_dap()                                # region ROIs left out
jf.live.rois_to_dap(regions="bbox", crystal=si)      # region ROIs as their enclosing rectangles
```

The rectangle holds other pixels too (a whole ring gives nearly the full
image; `rois["spot"].fill_fraction()` says how much of the box the region
is). It stays fixed while the region moves with the diffractometer, so make it again
after a move.

## Geometry and projections

```python
jf.live.set_geometry(distance=300, center=(515, 257))   # mm; (column, row) of the arm direction
si = rob.recspace.si                                     # any recspace crystal (UB)

jf.live.project("tth", "azimuth").plot(log=True)         # cake
jf.live.project("q", n=100).plot()                       # |q| profile
jf.live.project("h", "l", crystal=si, roi="peak").plot(log=True)
jf.live.roi_center("peak", crystal=si)                   # intensity-weighted h, k, l, 2theta, q of the ROI
c = jf.live.coordinates(crystal=si)                      # per-pixel arrays: tth, azimuth, gamma, delta, q, q*_lab, qx/qy/qz, h, k, l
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
