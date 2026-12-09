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

| Pane | Contents |
|---|---|
| Detector | Last frame, mean since the diffractometer last moved, laser on, laser off, on−off, (on−off)/off. Colour maps, lin/sqrt/log/asinh scales, a diverging map for differences, percentile or manual range. Hover readout of 2θ, azimuth, γ/δ, \|q\| and h k l. Shift-drag draws a ROI, which is written back to `jf.live`. |
| 3D | Every diffractometer position leaves its patch of the Ewald sphere, in q (sample frame) or h k l. Patches are kept until "clear 3D", so a scan builds a 3D map. Options: surfaces or points, opacity, vertices per patch, auto-store on move, keep N, reciprocal lattice ±N with near-Ewald highlighting, Ewald sphere, unit cell, labels, axes, views along a*, b*, c* and the beam, PNG, JSON export. |
| Planes | Cutting planes in h k l: presets HK, HL, KL, HHL or any u, v, w. Each plane has an offset slider (or is dragged in 3D by its handle), a thickness and a snap. Focus dimming of everything off the plane. |
| Plane cut | The stored intensity within the slab of the selected plane, as a 2D map in plane coordinates. |
| Angular map | Every pixel seen so far at its detector angles: γ/δ (cartesian), γ/δ polar (a sky map: δ = 0 on the outer circle, 90° in the centre, γ around, beam at the top), polar (2θ radial, azimuth around), cake (2θ vs azimuth), \|q\| vs azimuth. Combine as mean, max or latest. |
| ROI trace | ROI sums per frame, coloured laser on / off. |
| ROI vs parameter | One point per diffractometer position (or per watched parameter): on, off, on−off. |

## Scales, zoom and ranges

Every plot has its own range control in its header:

- **Colour panes** (detector, plane cut, angular map): `auto` (percentiles of
  the visible part, every update), `smooth` (auto, eased so it does not
  flicker), `grow` (only widens), `hold` (frozen at the current range) and
  `manual` (min and max fields). ↺ rescales once. The sidebar's "range" sets
  all panes at once, and its percentiles define "auto". The 3D view uses the
  detector's range.
- **Line plots** (ROI trace, ROI vs parameter): x window (all, or the latest N
  frames or positions, scrolling), y `auto`, `grow`, `hold` or `manual`, log y,
  and ↺.
- **Mouse:** the wheel zooms (on line plots x; shift-wheel y), drag pans,
  shift-drag on a line plot zooms to a box, and double-click returns to the
  automatic view. On the detector, shift-drag still draws a ROI.

Zooming into the angular map or plane cut magnifies the binned map. For finer
detail, raise "grid" (angular map) or "cut grid" (planes).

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
  connect to `live_stream`). It runs the streamvis conversion
  (`jungfrau_utils`) and bins on the fly. Frames that arrive while it is busy are dropped
  (queue of 8), so it never holds the DAQ back.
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
| `POST /api/position` | angles, energy, matrices, parameters (from the client) |
| `POST /api/config` | geometry, ROIs, bin, laser key, planes, address |
| `POST /api/roi`, `/api/reset`, `/api/acquire`, `/api/stop` | |

## Untested on the beamline

It was developed and tested on simulated data only (`eco/jfview/simulate.py`,
`tests/test_jfview.py`). Still to check at Bernina:

- the real stream address and message format;
- `jungfrau_utils` conversion speed at full rate;
- the DAP stream address;
- the sign conventions of the detector orientation for the real mounting.

Set the geometry in the "Detector geometry" section and press "save to eco"
once it fits.
