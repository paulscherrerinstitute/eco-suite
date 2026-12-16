# jfview: live JUNGFRAU data in reciprocal space (playground)

`eco.jfview` is an optional browser viewer for the live stream of a JUNGFRAU
detector. Nothing in eco imports it. It is loaded only when you call
`jf.live.viewer()`, and it runs in its own process (like eco's camera viewer),
so a slow browser or a crash cannot block the eco session.

![jfview overview](images/jfview_overview.png)

*Replay of a simulated Si scan: detector image with a ROI, 3D h k l view with
stored Ewald-sphere patches, reciprocal lattice and two cutting planes, the HH L
plane cut, the γ/δ map, the ROI trace per frame (laser on/off), and the ROI
against the scan position (on, off, on−off).*

## Quick start

```python
v = rob.det_diff.live.viewer(crystal=rob.recspace.si)   # opens the browser
v.url
v.watch(delay=las.delay, T=thc.lakeshore.temp_A)        # stored per position
v.history()                                             # DataFrame: position, parameters, ROI sums on/off
v.stop()
```

Without a beamline:

```bash
python scripts/demo_jfview.py
```

This starts a simulated crystal, detector stream and scan program. Options are
`--port`, `--no-browser`, `--inprocess` and `--duration`.

To make a self-contained HTML file that replays a recorded simulated session
(no server, opens from disk):

```bash
python scripts/make_jfview_mockup.py jfview_mockup.html
```

## What the page offers

The page opens with two panes side by side: the detector and "ROI vs
parameter" (against time). The others are switched on under "Panes". Panes
are tiled. Drag one by its title bar onto another: dropping it on a left or
right edge puts it in a new column, top or bottom stacks it above or below,
and the middle swaps the two. Drag the gaps between panes to resize them.
"Reset layout" returns to the two panes. The layout is kept in the browser
(per address and port).

| Pane | Contents |
|---|---|
| Detector | Last frame, mean since the diffractometer last moved, laser on, laser off, on−off, (on−off)/off. Colour maps, lin/sqrt/log/asinh scales, a diverging map for differences, percentile or manual range. Hover readout of 2θ, azimuth, γ/δ, \|q\| and h k l. Shift-drag draws a ROI, which is written back to `jf.live`. Region ROIs (from the angular map) are shown as tinted pixels. |
| 3D | Every diffractometer position leaves its patch of the Ewald sphere, in q (sample frame) or h k l. Patches are kept until "clear 3D", so a scan builds a 3D map. Options: surfaces or points, opacity, vertices per patch, auto-store on move, keep N, reciprocal lattice ±N with near-Ewald highlighting, Ewald sphere, unit cell, labels, axes, views along a*, b*, c* and the beam, PNG, JSON export. |
| Planes | Cutting planes in h k l: presets HK, HL, KL, HHL or any u, v, w. Each plane has an offset slider (or is dragged in 3D by its handle), a thickness and a snap. Focus dimming of everything off the plane. |
| Plane cut | The stored intensity within the slab of the selected plane, as a 2D map in plane coordinates. |
| Angular map | Every pixel seen so far at its detector angles: γ/δ (cartesian), γ/δ polar (a sky map: δ = 0 on the outer circle, 90° in the centre, γ around, beam at the top), polar (2θ radial, azimuth around), cake (2θ vs azimuth), \|q\| vs azimuth. Combine as mean, max or latest. Shift-drag draws a region ROI in the map's coordinates (see below). |
| ROI trace | ROI sums per frame, coloured laser on / off (off by default). |
| ROI vs parameter | x = **time** (the default): one point per block, the mean of its frames, split into laser on / off; in the full stream one point per frame. Any other x (position, angles, watched parameters, energy): one point per diffractometer position, the mean of all its frames: on, off, on−off. |

### Region ROIs from the angular map

**Shift-drag in the angular map** draws a ROI in that map's coordinates
instead of detector pixels:

| Mode | Drag selects |
|---|---|
| γ / δ (cartesian) | a γ range and a δ range |
| cake | a 2θ range and an azimuth range |
| \|q\| / azimuth | a \|q\| range and an azimuth range |
| polar (2θ radial) | a sector: 2θ between the two radii, azimuth from the first to the second point (the short way) |
| γ / δ polar | a sector: δ between the two radii, γ from the first to the second point |

With **alt** held, only the first range is taken: a whole 2θ or \|q\| ring, all
δ at those γ, and so on. The ROI is stored as ranges
(`{"ranges": {"tth": [lo, hi], "azimuth": [lo, hi]}}`, a `RegionRoi` in
`jungfrau_live`). For every diffractometer position the server converts it into a
boolean mask of the full-resolution image, from the same pixel coordinates
as `jf.live.coordinates`, and sums it per frame like a rectangle. Trace, history and
the scan counter work the same way.

The detector image tints the pixels each region selects at the current
position. The angular map tints them in any mode and outlines the region in
its own coordinates. Region ROIs go to `jf.live` like rectangles. The mask itself:

```python
v = jf.live.viewer(crystal=si)
m = v.pixel_mask("ring")                # bool, full image shape, current position (from the viewer)
m = jf.live.pixel_mask("ring", crystal=si)   # the same in eco, once synced
```

![region ROIs](images/jfview_region_rois.png)

*Simulated Si: a 2θ/azimuth sector (orange, drawn in the polar map), a γ/δ box
(green) and a whole |q| ring (purple, alt-drag). Left: the pixels they select on
the detector at this position. Right: the polar map with the outlines.*

`GET /api/roi_mask?name=ring` serves it as one byte per pixel (shape in the
`X-Meta` header).

DAP takes rectangles only. On the detector image each region shows, dotted,
the smallest rectangle holding all its pixels at this position. The **▭**
button next to a region ROI in the list stores that rectangle as an ordinary
ROI ("<name>_box"). "ROIs → DAP" asks whether to send the region ROIs as these
rectangles (listing each with how much of it the region fills) or to leave
them out. The rectangle holds other pixels too, and does not follow the
region when the diffractometer moves.

### ROIs to DAP (online processing) or the DAQ (data storage)

ROIs drawn in the page go to `jf.live` (with "auto → eco", or "→ eco").
**apply ROIs…** asks where the ROIs shown in the page should be used:

- **DAP, online processing**: per-frame `roi_intensities` (bs channels), from now on;
- **DAQ, data storage**: sf-daq's `roi` for the detector (`jf.config_daq.storage_rois`).
  From the next run the data file holds one cropped dataset per ROI,
  `data/<JF>:ROI_<name>/data` (with its own pixel mask and position in `meta`),
  and **no full image**. The raw file is removed too unless `keep_raw_data` is on.

Both take rectangles only. Region ROIs are left out, or sent as the rectangles enclosing
their pixels at this position (a checkbox in the dialog, showing how much of each rectangle the region fills).
For the DAQ, the dialog lists the crops in rows / columns and their size, and what it
replaces. It also says when the stored image would not be the one drawn on:

- adc_to_energy off: sf-daq applies ROIs only to converted data;
- apply_tile_geometry off: other pixel coordinates;
- downsampling: jungfrau_utils does no ROIs then.

In those cases the write is refused unless "write anyway" is ticked.
"DAQ: full images again" removes the storage ROIs. jungfrau_utils refuses a crop
that reaches the last row or column, so such crops are made one pixel smaller. The
line under the button shows what the DAQ stores now.

**DAP:** the ROIs go, in their order, into the
detector's DAP settings (`roi_x1 … roi_y2`, so DAP's `roi_intensities`
follow that order). The other DAP
settings are kept: they are read from the broker just before the write.
The write is done by the eco session (the jfview process never talks to
DAP), through `jf.live.rois_to_dap()`. This is allowed by default; to
switch DAP writes off in a session:

```python
from eco.detector.jungfrau_live import JungfrauLive
JungfrauLive.allow_dap_write = False    # every detector; or jf.live.allow_dap_write = False
```

The page shows whether writes are allowed and the result of the last write
(or its error). **show DAP ROIs** (also "DAP" in the detector header) draws
the ROIs DAP uses now, dotted, as DAP 0, 1, …. The eco session reads them from
the broker only while a page has this on, at most every 10 s. The broker is
single-threaded, so it is not polled faster than that.

## Scales, zoom and ranges

Every plot has its own range control in its header:

- **Colour panes** (detector, plane cut, angular map): `auto` (percentiles of
  the visible part, every update), `smooth` (auto, eased so it does not
  flicker), `grow` (only widens), `hold` (frozen at the current range) and
  `manual` (min and max fields). ↺ rescales once. The sidebar's "range" sets
  all panes at once, and its percentiles define "auto". The 3D view uses the
  detector's range.
- **Line plots** (ROI trace, ROI vs parameter): x window (all, or the latest N
  frames, blocks or positions, scrolling), y `auto`, `grow`, `hold` or `manual`, log y,
  and ↺.
- **Mouse:** the wheel zooms (on line plots x; shift-wheel y), drag pans,
  shift-drag on a line plot zooms to a box, and double-click returns to the
  automatic view. On the detector, shift-drag still draws a ROI.

Zooming into the angular map or plane cut magnifies the binned map. For finer
detail, raise "grid" (angular map) or "cut grid" (planes).

## On a console, viewed from elsewhere

Run it in the eco session on the console, where the stream and the
diffractometer are local (no `ECO_JF_SOCKS_PROXY` there):

```python
v = rob.det_diff.live.viewer(crystal=rob.recspace.si, open_browser=False, port=8795)
v.url          # http://127.0.0.1:8795/  -- only on the console's loopback
```

The page has no login, so it binds to 127.0.0.1 only. From a workstation
with an ssh connection multiplexed to that console (`ControlMaster`), add a
port forward to the running connection instead of opening a new one:

```bash
ssh -O forward -L 8795:127.0.0.1:8795 <console>   # then http://127.0.0.1:8795/
ssh -O cancel  -L 8795:127.0.0.1:8795 <console>   # when done
```

Without a master connection, `ssh -N -L 8795:127.0.0.1:8795 <console>` does
the same. The forward must go to the console the session runs on, since
`127.0.0.1` there is that console's own. A dynamic (`-D`) forward also
reaches it, but browsers bypass proxies for `localhost`/`127.0.0.1` unless
told otherwise. If port 8795 is taken on the shared console, pick another one;
`port=0` picks a free one (see `v.url`).

## Architecture

```
eco session                                   jfview process (server.py)            browser
-----------                                   --------------------------            -------
JungfrauLive (ROIs, geometry, address)  --->  ZMQ SUB to the streamvis stream
JFView client thread, every `interval` s:     Binner, Accumulator (last/all/on/off),
  POST /api/position  (angles, energy,        RoiStats, position history     --->  page.html + geom.js + three.js
  hklforge D, S, UB, watched parameters)      HTTP: /api/frame (float32 binary),     pixel -> q -> h k l on the GPU side,
  GET  /api/state -> ROIs, geometry back      /api/state, /api/trace, /api/history   3D patches, planes, maps
```

- **Stream.** The server connects as a passive SUB to the sf-daq
  `streamvis_stream` (see [jungfrau_streams](jungfrau_streams.md); never
  connect to `live_stream`). By default it subscribes only to blocks of 10
  consecutive frames every second (filtered on the DAQ node by frame number,
  "stream" in the Status panel, `v.set_block(100, 5)`, `viewer(block=,
  block_interval=)`; 0 = full stream, after a confirmation in the page). In
  block mode the "last frame / block" channel is the mean of the current
  block. It runs the streamvis conversion (`jungfrau_utils`) and bins on the
  fly. Frames that arrive while it is busy wait in a queue of up to two blocks
  (at most 250 frames), beyond that they are dropped; the DAQ is never held
  back.
- **Geometry.** The client uses `recspace`/hklforge (`rc.GEOMETRY`) to build
  the detector matrix D, the sample matrix S, the beam and UB, and sends them
  with every position. The page maps each pixel as `kout = D·v`,
  `q_lab = k (kout − beam)`, `q_phi = Sᵀ q_lab` and `hkl = UB⁻¹ q_phi`
  (`geom.js`). A test checks this against
  `eco.detector.jungfrau_live.pixel_coordinates` to about 1e-6.
- **Transfer.** Images are sent as raw float32 (4 channels × binned image)
  with metadata in a header. There is no JSON or PNG encoding, so a 1030² frame at bin 4 is
  about 260 kB.
- **Lifecycle.** The server exits when the eco process is gone
  (`--parent-pid`). `inprocess=True` runs it in a thread instead, for
  debugging.

## Scanning against the viewer

`JFView.counter()` returns a counter that follows eco's duck-typed counter
protocol. At each step it collects N frames in the jfview process and returns
their ROI sums (all, on, off, diff):

```python
c = v.counter("jfview")
scan.ascan(rob.eta, -0.5, 0.5, 20, 50, counters=[c])   # 50 frames per step
c.values()
```

`v.acquire(n)` does the same once, and `v.reset("accumulation" | "history" | "trace" | "all")`
clears the stored data on the server. The 3D patches live in the page ("clear 3D").

## HTTP API (server.py)

| | |
|---|---|
| `GET /api/state` | status, rates, geometry, ROIs, config version |
| `GET /api/frame` | float32 `[4, h, w]` (last, mean, on, off); `X-Meta` header with the position and counts |
| `GET /api/trace?since=` | per-frame ROI sums |
| `GET /api/history` | per-position ROI sums and parameters |
| `GET /api/roi_mask?name=` | boolean pixel mask of one ROI at the current position (uint8, full resolution; shape in `X-Meta`) |
| `POST /api/position` | angles, energy, matrices, parameters (from the client) |
| `POST /api/config` | geometry, ROIs, bin, laser key, planes, address, block, interval |
| `POST /api/dap` | `{show}`: eco reads DAP's ROIs for the page; `{write: true, target: "dap" \| "daq"}`: eco writes the viewer's ROIs to DAP or to the DAQ's storage ROIs (refused if `allow_dap_write` / `allow_daq_write` is False); `regions: "bbox"` sends region ROIs as their enclosing rectangles; `force` writes to the DAQ despite settings problems; `{target: "daq", clear: true}`: full images again |
| `POST /api/roi` | `{name, x1, x2, y1, y2}` (rectangle), `{name, ranges: {axis: [lo, hi]}}` (region), `{name, bbox_of: region, margin}` (the rectangle enclosing a region now), `{name, remove: true}` |
| `POST /api/reset`, `/api/acquire`, `/api/stop` | |

## Untested on the beamline

Developed on simulated data (`eco/jfview/simulate.py`, `tests/test_jfview.py`)
and run against JF01's real stream through an ssh tunnel (2026-12-09: stream
address, message format, conversion, ROIs and block subscriptions work).
Still to check at Bernina:

- with diffractometer positions from a real eco session (on a console);
- the sign conventions of the detector orientation for the real mounting.

The DAP's own streamvis stream cannot be subscribed (its workers' PUB sockets
connect to streamvis), see [jungfrau_streams](jungfrau_streams.md).

Set the geometry in the "Detector geometry" section and press "save to eco"
once it fits.
