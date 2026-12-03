# Simulated scan targets: `sim`

To try a scan, develop a scan feature or test an adaptive scan, you need
something to scan that gives a known answer. `sim` holds in-memory motors and
detectors with a signal behind them: no EPICS, no beam, no hardware. Its motors
and detectors behave like real ones, with move overhead, settling, backlash,
readback noise, slow update rates, lag and drift.

`sim` is there in every session: in the bernina namespace, and in a session
started without an instrument (`eco` with `scope =` empty in `.ecorc`, e.g. on
a laptop), which has `sim` and a plain `scans`. Typing `sim` shows its
signals, like any other device.

```python
sim.peak.signal.scans.ascan(sim.peak.x, -2, 2, 41, 0.2)      # 41 points, 0.2 s each
scans.ascan(sim.peak.x, -2, 2, 40, 0.2, counters=[sim.peak.signal])   # the same, through scans
```

The second form works because scans take detectors as counters (see
{doc}`scanning`): `counters=` replaces the default counters, so the DAQ is
not involved.

## The signals

| Component | Axis | Signal |
|---|---|---|
| `sim.step` | `x` | an edge (error function): position and width |
| `sim.peak` | `x` | a Gaussian peak on a background |
| `sim.gradient` | `x` | mostly linear, slightly curved |
| `sim.peak2d` | `x`, `y` | a tilted, asymmetric 2-D Gaussian |
| `sim.thz_focus` | `par_x`, `par_z`, `par_rx`, `mir_rz`, `mir_rx`, `delay` | THz focused by a parabola onto a probe spot (below) |
| `sim.oscillation` | `delay` | pump-probe: a step at t0 plus one damped oscillation |
| `sim.oscillations` | `delay` | the same with three overlaid modes |
| `sim.oscillation_tt` | `delay` (s) | pump-probe with arrival-time jitter and a timetool `tt` (fs), below |

Each one has its axes and a `signal` detector. A shared `sim.beam` multiplies
every signal by the same shot-to-shot intensity, which `sim.beam.i0` reads,
so normalising `signal / i0` works as on real data.

### `sim.thz_focus`: a target for alignment

The electro-optic signal of a single-cycle THz pulse (1 THz), focused by an
off-axis parabola (f = 50 mm, waist 0.3 mm) onto a small probe spot, at the
probe `delay` (ps). It is built for {doc}`optimize`, with the couplings that
make the real alignment hard:

- `par_x` moves the spot 1:1. A mirror tilt (`mir_rz`, `mir_rx`, deg) moves it
  by 2 f × angle, a parabola tilt (`par_rx`) by f × angle. So a tilt can be
  compensated by a translation or by the other tilt. Along these ridges only
  the weak `aberration` (spot broadening by the off-axis incidence,
  2 × mirror angle − parabola angle) picks out the right point.
- `par_z` defocuses (Rayleigh length 1 mm).
- Moving the parabola in x or z lengthens the THz path (1 mm = 3.34 ps), so
  the waveform shifts against the probe delay. The delay has to follow.
- The waveform's side lobes (±1 ps) are local maxima in the delay.

All model parameters are settings (`sim.thz_focus.x0`, `.waist`, `.t0`, ...).
At the defaults the maximum, 1.02, is at `par_x` 0.12, `par_z` 0.15, `par_rx`
0.05, `mir_rz` 0.03, `mir_rx` −0.02 and `delay` 0.7, and all axes start at 0.


### `sim.oscillation_tt`: jitter and a timetool

Pump-probe as at an XFEL: the laser `delay` stage is in **seconds**, every
shot arrives a random `arrival` offset off its nominal time (50 fs rms,
`sim.oscillation_tt.arrival.jitter`), and the timetool `tt` measures that
offset per shot in fs (5 fs rms noise, `.tt.noise`). The `signal` sees the
true delay, so per shot

```text
corrected delay [fs] = delay * 1e15 + tt
```

By default a step at t0 = 0 plus one damped oscillation with a 100 fs
period (10 THz), time resolution 20 fs; `t0`, `resolution` and the mode
parameters are in fs (`mode1.frequency` in 1/fs). With 50 fs jitter the
oscillation is mostly washed out against the stage delay and comes back
against the corrected one. `shots(n)` gives the last n shots with every
value of each shot together, as the DAQ records them:

```python
o = sim.oscillation_tt
o.delay.mv(25e-15)
d = o.shots(2000)              # pulse_id, delay (s), tt (fs), signal, arrival (fs, the truth)
d["t_corr"] = d.delay * 1e15 + d.tt
```

`arrival` is the true offset, which only a simulation knows. Scans read
`signal` and `tt` like any detectors, but shot by shot only within the same
shot; for shot-accurate pairs use `shots()`.

The signal's parameters (`sim.peak.center`, `.fwhm`, `.amplitude`,
`.background`, ...) are ordinary adjustables, read when each value is
produced. Move them while a scan runs to see how a scan (or an adaptive
strategy) copes with a peak that moves:

```python
sim.peak.center.mv(1.2)
sim.peak.truth([0.5, 1.0, 1.2])      # the noise-free model at these positions
```

## Behaving like a real device

Axes and detectors carry timing and noise parameters, with presets for typical
devices:

| Axis presets | Detector presets |
|---|---|
| `ideal`, `stepper`, `piezo`, `delay_stage`, `goniometer`, `electronic_delay` | `ideal`, `diode`, `epics_slow`, `electrometer`, `lockin`, `camera_roi`, `thermal` |

```python
sim.peak.x.apply_preset("stepper")           # one axis
sim.peak.signal.apply_preset("electrometer") # one detector
sim.peak.apply_presets(axis="piezo", detector="lockin")
```

or for everything at once, when building your own:

```python
from eco.devices_general.simulated_signals import SimulatedSignals
sim2 = SimulatedSignals(axis="stepper", detector="diode", delay_axis="delay_stage")
```

Axis parameters: `overhead` (latency before motion starts), `speed`,
`settle_time`, `backlash` (on reversal the load stays put until the play is
taken up; the readback shows the motor side), `readback_noise`, and `jitter`
(of the physical position, as for pump-probe timing jitter).

Detector parameters: `update_rate` (values per second, held in between),
`response_time` (a first-order low-pass, as for an electrometer or lock-in),
`dead_time` (the value describes the state that long ago), `read_latency`
(each read blocks), `noise`, `noise_rel` (relative, shot-noise-like) and
`drift` (signal units per hour).

The noise is reproducible within a detector tick: reading twice in the same
tick gives the same value, as for a real record that has not updated yet.

## Beam-synchronous channels, prompt and late

`sim.bs_source(delay=10)` is a simulated dispatcher for escape streams
(`eco/devices_general/simulated_streams.py`): `SIM:I0` (the beam) and one
channel per signal (`SIM:PEAK`, `SIM:STEP`, ...), at 100 Hz with
SwissFEL-like pulse ids. The signal channels arrive `delay` s after their
pulse, by default 10 s as a Jungfrau ROI does; `delay=0` makes them prompt.
As at the beamline, the late channel has a connection of its own, and its
events carry `SIM:I0` of the same pulse.

```python
src = sim.bs_source(delay=10, delay_jitter=0.3)
jf = src.stream("SIM:PEAK")                       # an escape Stream
src.set_delay(2.0)                                # change it while running
```

For other channels, `SimBsSource({"name": detector_or_function, ...},
delay={...}, every={...})`; `every=2` gives data on every second pulse
only, as for a Jungfrau at 50 Hz.

See also: {doc}`adaptive_scans`, which uses `sim` for its examples.

```{admonition} Did you know?
:class: tip

`sim.peak.truth(x)` is the noise-free model: compare it with what a
scan or an adaptive strategy found ({doc}`adaptive_scans`).
```
