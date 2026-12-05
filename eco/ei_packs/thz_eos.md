---
title: THz chamber, cube and EOS alignment
words: [thz, terahertz, thc, eos, electro-optic, weighted_diff, diode1, diode2, parabola, parabolas, cube, inc_x, inc_z, inc_ry, inc_rz, delay_eos, collimating, focusing, focus, ocb, tia]
---
- Setup (`t = gps.thc`, High_field_thz_chamber with the cube): the THz goes
  through the 6" parabola in the cube (collimating; `t.inc_x`, `t.inc_z`,
  `t.inc_ry`, `t.inc_rz`), then the 2" parabola in the chamber focuses it
  onto the EO crystal (`t.x` along the collimated beam, `t.z` along the
  focused beam, y up; tilts `t.rx`, `t.ry`, `t.rz`). All SmarAct
  (`SARES20-MCS2:MOT_10..18`). The probe delay is `las.delay_eos`.
- EOS read-out: `t.eos.diode1`, `t.eos.diode2`, `t.eos.weighted_diff` (bs
  channels, also on `ocb` and `tia`; other channels with
  `eos_channels={...}`). `get_current_value()` reads the PV; `.scans` counts
  bs shots (exposure in shots, 100 Hz), so `t.eos.weighted_diff.scans.optimize(...)`
  needs no DAQ.
- Measured 2026-12-05 at the optimum region (weighted_diff ~60, noise of a
  200-shot point ~0.04-0.17): steps for ~10 % change -- x 0.021 mm,
  z 0.029, ry 0.059, rx 0.096, rz 0.116 (IOC units: z shows "deg", rx and rz
  "mm" -- labels look wrong; ry and rz have no soft limits). Signal response:
  no dead time, time constant ~70 ms, settling 0.2 s. The x signal is flat
  within +-5 um, falls to ~2/3 at +-50 um and changes sign beyond +150 um
  (timing: the delay moves with x).
- The SmarAct axes stop 0.1-1 um outside their 0.1 um deadband (RDBD 1e-4
  mm, RTRY 1) and moving one axis disturbs the others by ~1 um; eco
  re-sends (move_tolerance), but each miss costs a ~10 s stall check, so
  moves take ~70 % of a run. Raising RDBD to ~1e-3 on these axes would make
  runs several times faster.
- First 5D run of the focusing parabola (2026-12-05, 239 points, 40 min,
  `.../p23620/res/run_data/tmp/2026-12-05_15:15:03.optimize.json`): 59.97 ->
  63.77 (+6.4 %), mostly by rz (-0.50) and rx (-0.26); x +21 um, z -15 um,
  ry -0.02. The sharpest direction mixes all five axes (x, z, ry, rx, rz
  coupled), so single-axis tweaking converges slowly.
- Recommended order: (1) focusing parabola, 5 axes, delay fixed at the
  waveform peak: `[t.x],[t.z],[t.ry],[t.rx],[t.rz]`; (2) cube 4 axes
  `[t.inc_ry],[t.inc_rz],[t.inc_x],[t.inc_z]` (expect smaller angular
  steps); (3) all 9 together with `prior=` and, only if the peak timing
  moves, `follow={las.delay_eos: "calibrate"}` with the delay as an axis.
  Tests: always `return_at_end=True`.

```python
t = gps.thc; w = t.eos.weighted_diff
s = w.scans.optimize([t.x, 2e-3], [t.z, 1e-3], [t.ry, 1e-3], [t.rx, 1e-3], [t.rz, 1e-3],
                     exposure_def=200, find_steps=True, find_latency=True,
                     prior="last", return_at_end=True)
```
