# Optimizing scans

Aligning a focusing setup means turning several knobs that act on the same
signal: the parabola translations, its tilts, the steering mirror in front of
it, and the delay, which has to follow every change of the path length. Done
by hand that is a long series of small scans, one knob at a time, with the
knobs pulling against each other. `scans.optimize` takes over that loop: you
name the knobs and a step for each, it maximises the signal, finds which
*combinations* of knobs matter, calibrates how the delay has to follow, and
checks whether a better maximum could hide elsewhere. Every point it measures
is an ordinary scan step, recorded by the DAQ like any other scan.

## Try it without hardware

`sim.thz_focus` simulates a THz focus at a probe spot: a parabola
(`par_x`, `par_z`, `par_rx`), a steering mirror before it (`mir_rz`,
`mir_rx`) and the probe `delay`, coupled as in the real setup (details in
{doc}`simulated_targets`). All axes start at 0, where the signal is about 0.2;
the best possible is 1.02.

```python
t = sim.thz_focus
s = scans.optimize(
    [t.par_x, 0.03], [t.mir_rz, 0.05], [t.delay, 0.08],
    exposure_def=0.2, feedback=t.signal,
    follow={t.delay: "calibrate"},
)
```

After about 100 points (30 s) it stops at a signal of 1.00 and prints what it
found:

```text
optimize: no clear maximum along sim.thz_focus.delay yet; calibrating later
optimize: cycle 1: 0.918 (gain +0.687, noise 0.02)
optimize: cycle 2: 0.9728 (gain +0.0548, noise 0.02)
optimize: cycle 3: 1 (gain +0.0276, noise 0.02)
optimize: calibrated: d(sim.thz_focus.delay) = +3.358*d(sim.thz_focus.par_x) +0.04321*d(sim.thz_focus.mir_rz); it follows from now on
optimize: cycle 1: 0.9912 (gain +0.0077, noise 0.017)
optimize: check: a better maximum is possible (bound 2.41 > best 0.991)
optimize: check: 1.01 where 0.0919 was expected -- searching around it
optimize: check: 5 check point(s) measured, none better (highest 1.012); 20 candidate(s) still allow a better maximum
optimize: best point measured 3x: 0.9999 +- 0.021
...
optimize: 99 points, best 1.012 (noise 0.017)
  sim.thz_focus.par_x            +0 -> +0.202751  (+6.76 steps)
  sim.thz_focus.mir_rz           +0 -> -0.0211966  (-0.42 steps)
  sim.thz_focus.delay            +0 -> +0.474657  (+5.93 steps)
  sim.thz_focus.delay follows: +3.358 per sim.thz_focus.par_x, +0.04321 per sim.thz_focus.mir_rz
  directions (curvature per step^2; components in axis units per step):
    dir0: -0.113   sim.thz_focus.par_x +0.00516, sim.thz_focus.mir_rz +0.0493
    dir1: +0.00861   sim.thz_focus.par_x -0.0296, sim.thz_focus.mir_rz +0.0086
  check: 5 check point(s) measured, none better (highest 1.012); 20 candidate(s) still allow a better maximum
```

- **calibrated**: at first the delay is too far from its best to calibrate.
  After the first local optimisation it is not, and from then on the delay
  follows the parabola by 3.36 ps per mm. The simulation's true value is
  1/c = 3.34 ps/mm. The 0.04 ps/deg for the mirror is nothing within the
  noise; it changes no path.
- **directions**: the two combinations of parabola x and mirror tilt that
  matter, with the delay following. `dir0` is steep (mostly mirror). `dir1` is
  flat: moving x against the mirror keeps the spot on the probe, and only the
  weak aberration of the off-axis incidence tells the points along it apart.
- **check**: one check point landed on that flat ridge, far from the measured
  points, at 1.01 where the model expected 0.09. A short search around it
  found nothing clearly better. The space is not exhausted after 5 check
  points ("20 candidates still allow a better maximum"); `check=30` covers it
  much better.

The scan ends sitting at the best point. Run the same with all six axes for a
full alignment (about 200 points).

With a shorter exposure (`exposure_def=0.05`) the noise is twice as high.
The run then still improves the signal, but the delay calibration needs a
clear maximum and may not happen, and along the flat ridges the point found
drifts with the noise. Exposure is the price of precision here, as in any
scan.

## Syntax

```python
scans.optimize(*axes, exposure_def=..., feedback=..., follow=None, limits=10,
               budget=None, max_points=None, repeats=3, pairs=True, max_step=4,
               cycles=4, check=5, restarts=1, plot=True,
               explore=False, explore_level=0.3, explore_tol=0.1,
               prior=None, state_file="auto", return_at_end="ask",
               find_steps=False, find_latency=False, latency_exposure=10,
               move_tolerance=0.1,
               counters=[], settling_time=0, description="", queue=None)
```

| Argument | Meaning |
|---|---|
| axes | `[adjustable, step]`, `[adjustable, step, (low, high)]` or `[adjustable, step, low, high]` |
| `step` | a move that changes the signal clearly near the optimum, some 10 %. Everything is counted in it: probes are ±1 step, `limits` and `max_step` are in steps. |
| `exposure_def` | exposure per point, in the unit of the first counter (as for every scan) |
| `feedback` | the live signal to maximise: a detector, a counter, `(counter, channel)` or `f(scan) -> (value, error)`, as for {doc}`adaptive_scans` |
| `follow` | see below |
| `limits` | steps allowed around the start (a number, or one per axis), always within the adjustables' own limits. An explicit range in an axis spec replaces it. |
| `budget`, `max_points` | optional: time (`"10min"`) or point limit. The optimisation also ends by itself. If a limit ends it, the best point is measured once more (one point over). |
| `repeats` | measurements of each probe centre (noise) and of the final best point |
| `pairs` | probe axis pairs too (needed for the directions and the calibration). `False` costs much less for many axes but sees no couplings. |
| `max_step` | largest single move of a line search, in steps |
| `cycles` | line-search cycles per local optimisation |
| `check` | points measured afterwards where a better maximum is still possible (0: none) |
| `restarts` | how often a better maximum found by the check restarts the optimisation there |
| `settling_time` | wait after each move. Give one if the detector reports with a delay. |
| `explore` | map around the optimum afterwards instead of the check: `True`, or a time (`"30min"`) as budget. See [Mapping](#mapping-explore) |
| `explore_level`, `explore_tol` | the mapped region: where the model allows more than this share of the peak; mapped when the uncertainty is below this share of the signal |
| `prior` | a stored optimisation or map (file, `scan.optimizer`, `scans.load_optimization(...)`): no probing, its directions and follow coefficients are used. Axes may be given as `[adjustable]` (stored step). `"last"`: the newest stored run over the same axes |
| `state_file` | where data and model are written (`"auto"`: next to the counters' data; `None`: nowhere) |
| `return_at_end` | `"ask"` (default): result printed and plotted, then stay at the optimum or go back. `True`: always back to the start; `False`: stay, no question. See [End of the run](#end-of-the-run) |
| `find_steps` | the given steps are only orders of magnitude: step and limits per axis are found first. See [Steps and limits found](#steps-and-limits-found-find-steps-timing-find-latency) |
| `find_latency`, `latency_exposure` | time the signal's response to a move and raise the settling time accordingly (bs feedback) |
| `move_tolerance` | a move that raises but ended within this fraction of the axis' step (or `{adj: amount}`) is accepted; otherwise sent once more |

## Delay that follows: `follow=`

The delay is coupled to the alignment: moving the parabola changes the THz
path, and the signal at a fixed probe delay drops long before the focus gets
worse. There are two ways to handle it.

**Calibrated** (`follow={delay: "calibrate"}`, the delay is one of the axes):
the delay is optimised like the other axes until the model has measured a
clear maximum along it, close to the current point. From then on its best
position is a linear function of the other axes, with coefficients from the
measured couplings. The delay is no longer searched; it moves along with every
step. The coefficients are printed, stored with the scan
(`scan_parameters["optimize"]["follow_coefficients"]`) and in
`s.optimizer.strategy.follow_coefficients`.

The calibration waits until the delay is near its best (within 0.3 steps):
further away the measured couplings are biased, because the signal is
field × waveform(delay) and the field changes look like timing there.
Starting far from time zero, it typically happens at the probe after the first
local optimisation, so the coefficients describe the optimum.

**Fixed** (`follow={delay: {t.par_x: 3.336, t.par_z: 3.336}}`, the delay is
*not* one of the axes): the delay moves by the given coefficient (delay units
per axis unit) times each axis' change from the start. Use this with
coefficients you know, for example from an earlier calibration. The delay's
own offset is not optimised then.

Several followers, and fixed followers next to a calibrated axis, are allowed.

## How it works

1. **Probe** the start: the centre `repeats` times (for the noise), ±1 step on
   every axis and, with `pairs`, both diagonals of every axis pair. A local
   quadratic model of the signal is fitted to these points. The eigenvectors of
   its curvature are the **directions**: coupled combinations of axes, sorted
   from the most to the least sensitive.
2. **Line searches** along these directions (first along the model's step to
   its maximum if it has one), in the style of RCDS (robust conjugate direction
   search, X. Huang, SLAC): steps grow until the signal is clearly (3 σ) worse
   than the best on the line, the bracket is filled, and a parabola through the
   points gives the line's maximum. The first move along a direction is the
   one its curvature says changes the signal by ~10 % (sharp directions short,
   flat ones long). Cycles are repeated while they gain more than 2 σ and more
   than 0.5 % of the signal. Between cycles the model and the directions are
   refitted from all data near the new point.
3. **Probe again** at the optimum: the final model and directions, and the
   calibration if it was not done yet (then one more cycle with the delay
   following).
4. **Check** for a better maximum elsewhere: a Gaussian-process model through
   *all* measured points, which assumes that unexplored regions could hold
   anything between the lowest and the highest signal seen. One at a time, the
   point with the highest upper bound (mean + 2 σ of the model) within the
   limits is measured and the model refitted. A value well above what the model
   expected there (the flank of another peak) gets a short local search around
   it. A clearly better maximum restarts steps 1–3 from there.
5. **Best**: the best point is measured `repeats` times. The scan ends there.

A point whose own error is far above the typical one (samples mixed up with
the move, a beam drop) is measured once more.

The live plot shows every point coloured by phase (probe, line, check, best)
and the highest value so far.

## After the scan

`s.optimizer` (also `scans.acquiring_scan.optimizer`):

| | |
|---|---|
| `s.optimizer.summary()` | the printout above |
| `s.optimizer.best()` | `{adjustable: value}` of the best point |
| `s.optimizer.move_to_best()` | go back there |
| `s.optimizer.virtual_axes()` | the directions as adjustables, in steps from the best point. Followers move along: `d = s.optimizer.virtual_axes(); d[1].tweak()` aligns by hand along the flat direction. |
| `s.optimizer.landscape()` | the measured field (below) |
| `s.optimizer.strategy.unexplored` | the points where the check still allowed a better maximum |
| `s.optimizer.predict({...})`, `.points(...)`, `.move_to(...)` | the model at a position, the measured points, go to one; see [Data and model](#data-and-model-stored-loaded-used-again) |
| `s.optimizer.state_file` | the file with data and model |

`landscape()` draws the signal of every point against its projection on each
direction (the "shadow" of the N-dimensional field), and the model's mean
and uncertainty on the plane of the two strongest directions through the best
point (`landscape(dims=["par_x", "mir_rz"])` for two axes instead):

![Landscape of the example above](images/optimize_landscape.png)

A slice can hide a maximum off its plane; the uncertainty map shows where the
data is thin. The check's verdict says whether candidates for a better
maximum remain: `none better ...; the model now allows no clearly better
maximum`, or `... N candidate(s) still allow a better maximum` if `check` ran
out. In six dimensions a handful of check points cannot cover the space; the
second answer is the honest one there, and `check=30` buys more certainty.

## End of the run

At the end, after the summary, the result is printed and plotted (window
"optimize result": every point, the start and the optimum as lines):

```text
optimize: signal at the start 0.2131 -> at the optimum 1.004 (+371 %)
optimize: the adjustables are at the optimum. Stay there (y) or go back to the start (n)? Staying in 10 seconds.
```

A complete run (also one whose budget ran out) ends at the optimum: the best
point is measured last. Without an answer it stays there; `n` moves
everything, the delay included, back to where it was before the scan.

A run that did not finish (Ctrl-C, an error, `stop`) is somewhere on its
way, not at the optimum, and says so:

```text
optimize: the run did not finish -- the adjustables are at the last point measured, NOT at the optimum.
Move to the optimum (o), back to the start (s) or stay here (n)? Back to the start in 10 seconds.
```

Ctrl-C at either question leaves everything where it is (when moving again
is not safe). In a queue the default is taken at once. `return_at_end=True`
always goes back to the start without asking, `False` never asks and stays.

Later, also from another session: the start is in the stored state.

```python
s.optimizer.result()                           # start, optimum, change, percent
s.optimizer.start_values()                     # {adjustable: value} before the run
s.optimizer.move_to_start()
scans.load_optimization(file).move_to_start()  # after a crash of the session
```

## Steps and limits found: `find_steps=`, timing: `find_latency=`

When the right step is not known, give only its order of magnitude and let
the run find it:

```python
s = t.eos.weighted_diff.scans.optimize(
    [t.x, 1e-4], [t.z, 1e-4], [t.ry, 1e-4], [las.delay_eos, 1e-15],
    exposure_def=200, follow={las.delay_eos: "calibrate"},
    find_steps=True, find_latency=True,
)
```

`find_steps=True`, before the optimisation:

1. the start is measured `repeats` times: the signal and its noise;
2. axis by axis, moves of 1, 2, 5, 10, 20, ... times the given step to both
   sides, until the signal changes clearly (4 noise sigma, and 10 % of the
   signal if that is more); the step is then interpolated to a change of
   about 10 % (near a maximum the change grows with the square of the step);
3. on, in doublings of that step to each side, until the signal falls below
   `explore_level` (30 %) of the peak or stops changing (the background);
   the limit is 1.5 times that far;
4. the run then counts every axis in its step found and stays within the
   limits found; they are printed, in the summary and stored.

The search goes up to 10^4 times the given step (`find_steps=1e3`: 1000
times), always within the adjustable's own limits and an explicit range in
the axis spec. An axis where nothing changes keeps its given step, with a
message. It needs signal at the start: from a dark start no step changes
anything. On a simulated peak it took about 25 points per axis.

`find_latency=True` (or the adjustable to move, default the first axis)
times how the signal follows a move: the start is measured, then a point two
steps away, `latency_exposure` (10) times as long. Its shots, counted from
the end of the move, give a dead time and a time constant (a step response
fitted to them), and the scan's settling time is raised by dead time + 3
time constants (printed). This needs shot-resolved feedback, a bs detector
such as `eos.weighted_diff`; with an EPICS counter it says so and skips.
The time is measured after the settling time already given: start with
`settling_time=0` to measure all of it.

## What is recorded

The scan is an ordinary step scan: DAQ files, run table, elog. Its points are
not on a grid, so the scan's mesh (`scan_parameters["mesh_specs"]`, see
{doc}`multidim_scan_data`) has kind `path`, one dimension per adjustable
(followers included) and a resolution of a tenth of each step. escape loads
it with `arr.mesh` like any other scan. `scan_parameters["optimize"]` holds the
axes, steps, start and best point, the noise, the phase of every point, the
directions and the follow coefficients.

## Mapping: `explore=`

`optimize` stops once it is sure about the maximum. To know the space
around it as well (how far a flat ridge reaches, where the signal is still
usable, what lies on the other side of it), let it explore afterwards:

```python
t = sim.thz_focus
s = scans.optimize(
    [t.par_x, 0.03], [t.mir_rz, 0.05], [t.delay, 0.08],
    exposure_def=0.2, feedback=t.signal,
    follow={t.delay: "calibrate"}, explore="10min",
)
```

It first optimises as usual: probe, line searches, calibration of the delay.
Then it maps, instead of the check:

- **Region**: around the optimum, along each direction as far as the
  quadratic model keeps the signal above `explore_level` (default 30 %) of
  the peak. Flat directions reach far, steep ones stay narrow, so the map
  follows the shape of the peak instead of a box.
- **Points**: in batches of five where the model (a Gaussian process
  through all points, with its own length per axis) is most uncertain,
  among the points where it still allows more than `explore_level` of the
  peak. Regions known to be dark are not measured again. Each batch is
  ordered to keep the moves short.
- **Widening**: once the model's uncertainty in the region is below
  `explore_tol` (default 10 %) of the signal, the region grows by 1.6 and
  mapping goes on, until it covers the limits.
- **Better maximum**: a point clearly above the best restarts the local
  optimisation there (`restarts` times), then mapping continues with all
  data.
- **End**: when everything within the limits is mapped, or with the
  budget. `explore="10min"` is the budget; `explore=True` with
  `budget=`/`max_points=`, or without, until mapped. Then the best point is
  measured again and the scan ends there.

On the simulation with three axes, mapping the whole ±10-step range took
about 100 points after the 90 of the optimisation.

`s.optimizer.landscape()` shows a map against the axes: the signal of every
point over each axis, and the model on the plane of the two free axes on
which the signal changes fastest (calibrated axes follow on it). Another
plane: `landscape(dims=["par_x", "mir_rz"])`, through another point:
`landscape(at={"par_x": 0.1})`.

## Data and model: stored, loaded, used again

Every optimisation (with or without explore) writes its data and model to a
file while it runs, next to the counters' data
(`res/run_data/tmp/<date>_<time>.optimize.json`, or `.explore.json`); the
name is printed at the end and in `s.optimizer.state_file`. A DAQ run also
keeps it in its scan_info (`scan_parameters["optimize"]["state"]`).
`state_file=None` writes no file, `state_file="path"` a given one.

```python
r = scans.load_optimization("/sf/bernina/data/p.../res/run_data/tmp/2026-12-05_14:02:11.explore.json")
r                                    # summary
r.landscape()                        # the map, as above
r.predict({"par_x": 0.12})           # (mean, sd); other axes at the best point, the delay following
r.points(above=0.8)                  # measured points above 0.8, best first, as dicts
r.points(near={"par_x": 0.2}, n=5)   # the five measured points closest to par_x = 0.2
r.move_to(r.points(n=1)[0])          # go there (the adjustables are found by name)
r.move_to({"mir_rz": -0.05})         # other axes to the best point, the delay following
```

A DAQ run's scan_info json loads the same way. Axis names may be given in
full (`"sim.thz_focus.par_x"`) or by their end (`"par_x"`). If the
adjustables are not in the session under their stored names, pass them:
`load_optimization(file, adjustables=[...])`, in the order of the axes and
followers.

### Re-optimising quickly: `prior=`

The stored model knows the steps, the coupled directions and how the delay
follows. A later alignment of the same setup needs none of the probing:

```python
s = scans.optimize(
    [t.par_x], [t.mir_rz], [t.delay],            # steps from the stored run
    exposure_def=0.2, feedback=t.signal,
    follow={t.delay: "calibrate"}, prior=r,      # or the file name
    check=0,
)
```

It measures the start (noise), searches the delay alone (time zero may have
moved), then lets it follow with the stored coefficients and runs line
searches along the stored directions. On the simulation, after a drift of
1.3 steps in x, one step in the mirror and two in the delay, this took 59
points instead of 205. Axes may get their own step (`[t.par_x, 0.02]`); axes
the stored run did not have are searched on their own. `explore=` works
with a prior too. After the first cycle only the directions that still
gained clearly (2 σ and a sixth of a percent) are searched again.

Measured on the THz chamber (10 axes incl. the EOS delay, 2026-12-05): the
full optimisation took 412 points; re-optimising with its stored model from
the old alignment (11 % below the optimum) took 125 points with the first
version of this mode, and re-optimising for the second pump pulse (4 %
below) took 69 points with the current one. On a model of the measured
landscape, from 10 starts 1-50 % below the optimum: 1117 points in total
before, 738 now, the median start within 1 % of the optimum after 19
points.

`prior="last"` takes the newest stored run over the same axes (in any
order) from the storage directory, one that got as far as a model. Together
with `find_steps=True` it is the automatic choice: the steps of the last run
if there is one (the given steps are then ignored and nothing is searched),
otherwise find them now:

```python
s = det.scans.optimize([t.x, 2e-3], [t.ry, 1e-3], exposure_def=200,
                       find_steps=True, prior="last")
```

## On the beamline

For the THz chamber with the cube (`xrd.thc`): the 6" parabola in the cube
collimates (`inc_*`), the 2" parabola in the chamber focuses onto the EO
crystal (`x` along the collimated beam, `z` along the focused one, tilts
`rx`, `ry`, `rz`). The signal is the EOS weighted difference, scanned with
its own counter (bs shots, without the DAQ):

```python
t = xrd.thc
s = t.eos.weighted_diff.scans.optimize(
    [t.x, 0.02], [t.z, 0.05], [t.ry, 0.02], [t.rz, 0.02],
    [t.inc_ry, 0.005], [t.inc_rz, 0.005],
    [las.delay_eos, 50e-15],
    exposure_def=200,                  # bs shots per point
    follow={las.delay_eos: "calibrate"},
    settling_time=0.2, budget="20min", check=10,
)
```

The steps here are placeholders: choose them so that one step changes the
signal by roughly 10 % near the optimum. Too small, and the curvature drowns in
the noise. Too large, and the probe already leaves the peak. The optimiser
maximises: on a negative EO peak, feed it the negated signal.
