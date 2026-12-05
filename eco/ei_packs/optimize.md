---
title: Optimising a signal (scans.optimize)
words: [optimize, optimise, optimizer, optimiser, optimization, optimisation, maximize, maximise, align, alignment, tune, tuning, peak, explore, prior, find_steps, find_latency, latency, follow, calibrate, steps, rcds, landscape]
---
- `det.scans.optimize([adj, step], ...)` maximises `det` (or `feedback=`)
  over the axes; `scans.optimize(..., feedback=det)` is the same. Every
  point is one scan step, stored like any scan. It moves hardware: say so.
- Design questions, in this order: (1) which signal, and is it a maximum
  (negate a negative peak: `feedback=` a function); (2) which axes, and
  which of them really matter -- fewer is faster, a 5-axis run takes
  ~150-250 points; (3) a step per axis = the move that changes the signal by
  ~10 % near the optimum (too small: drowns in noise; too large: leaves the
  peak); (4) exposure: the noise of one point should be well below that 10 %;
  (5) how it ends.
- Unknown steps: `find_steps=True` treats the given steps as orders of
  magnitude, goes up in decades (1-2-5) per axis until the signal changes by
  ~10 %, then finds where it falls off and uses that as the limits. Costs
  ~10-25 points per axis. Start a decade *below* the expected step.
- `find_latency=True` (bs detectors only) times the signal's response to one
  move along the first axis (or `find_latency=adj`) and raises the
  settling time of the whole scan to dead time + 3 time constants. The
  latency is a property of the signal chain, common to all axes.
- `prior=` a stored run (file, `s`, `scans.load_optimization(...)`) skips the
  probing: steps, directions and follow coefficients from it, much faster.
  `prior="last"` takes the newest stored run over the same axes;
  `prior="last", find_steps=True` is the automatic choice: what was learned
  last time, else learn it now.
- `follow={delay: "calibrate"}` (the delay also an axis) learns how the best
  delay depends on the other axes and then moves it along; `follow={delay:
  {adj: coef}}` with known coefficients. Only needed when moving the
  alignment shifts the timing (signal = field x waveform(delay)); first test
  without, with the delay fixed at the waveform's peak.
- `explore=True` or `explore="30min"`: after the optimum, map the region
  around it (shaped by how flat each direction is) for a model to reuse.
- Ending: `return_at_end="ask"` (default) prints start -> optimum and asks;
  `True` always goes back to the start (use it for tests and when unsure);
  `False` stays. An interrupted run offers the way back;
  `s.optimizer.move_to_start()` / `move_to_best()` any time afterwards.
- Stages that stop a fraction of a micron short: `move_tolerance=0.1`
  (default; fraction of the step, or `{adj: amount}`) accepts those; a bigger
  miss is sent once more. `resume_tries=1` survives one failed step.
- Afterwards: `s.optimizer.summary()`, `.landscape()`, `.points()`,
  `.predict({...})`, `.best()`; the stored file is printed at the end.
- Which run: (a) new setup, steps unknown -> groups with find_steps, then
  all together; (b) same setup, partly aligned (drift, other pump
  configuration, a day later) -> all axes with `prior=` the last full run:
  line searches along its directions, the sharp ones first, ~70-80 points
  for 10 axes (the full run: ~400); (c) is there more elsewhere? ->
  `explore=`. A cycle gaining < 0.5 % ends the run; with a prior only the
  directions still gaining are searched again. A landscape usually has few
  sharp directions and many flat ones: the flat ones cost little signal.
- Strategy for many axes: optimise in groups that are physically
  separate (e.g. focusing optic first, then the collimating one), each with
  its own run, then once all together with `prior=` per group's steps.
  `pairs=False` saves the pair probes (cheaper, no couplings).

```python
s = det.scans.optimize([m.x, 1e-3], [m.ry, 1e-3], exposure_def=200,
                       find_steps=True, find_latency=True, return_at_end=True)
s = det.scans.optimize([m.x], [m.ry], exposure_def=200, prior="last")
r = scans.load_optimization(path); r.landscape(); r.move_to_best()
```
