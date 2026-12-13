# Robot helpers: corridors, arm prediction, tool calibration

Three client-side helpers for the Stäubli TX200 (`rob`). None of them moves the
robot unless stated. They work with robot server 1.1.0 and later.

## Remote corridors

In remote mode a move is allowed only along a recorded corridor
([remote motion safety](robot_remote_safety.md)).

```python
rob.explain_remote_move(gamma=-172)     # allowed? if not: which corridor came closest, which axis was off
rob.plot_corridors()                    # 3-D, sky map, gamma/delta map, table of t_det and rotations
rob.plot_corridors(gamma=-170, delta=70)   # with a target marked
```

`explain_remote_move` applies the server's own rule (`eco.robots.corridors`,
tested against the server code), for example:

```
Not allowed in remote mode: no spherical corridor covers both start and target.
  corridor #0 (f_4mRad/t_onCollision01): start ok; target: gamma off by 1.00 deg (tolerance 1 deg)
```

## Predicting the arm's joints

The TX200 has two configurations where small tool moves can mean large joint
moves:

* **wrist singularity**, `j5 = 0`: j4 and j6 line up, and a straight or
  circular move passing near it can turn them by up to 180°;
* **stretched arm**, `j3 = 0`: the edge of the reach.

Before every spherical or cartesian move (`rob.move`, and single axes such as
`rob.spherical.gamma.mv`) eco asks the controller for the joint path it plans
and checks it (`eco.robots.arm_model.analyze_joint_path`). Nothing unusual:
the move goes ahead silently. Otherwise, for example:

```
Predicted arm motion:
  - the wrist passes through the singularity (j5 changes sign, 6.0 -> -6.0 deg): j4/j6 can turn by up to 180 deg
  - j4 turns 160 deg
Move anyway? [y/n]
```

```python
rob.preview_motion(gamma=-150)      # the analysis only
rob.motion_preview = "warn"         # print, don't ask; False: no check (saves ~0.5 s per move)
rob.move(gamma=-150, preview=False) # once
```

A map of where the wrist singularity lies around the current position:

```python
rob.plot_wrist_map(gamma_span=20, delta_span=15)
```

It uses an offline TX200 model (`eco.robots.arm_model.ArmModel`: the joint
conventions of bernina_urdf, numeric inverse kinematics) whose flange and frame
are fitted to poses the controller computes. The title states how closely the
model reproduces the controller (mm, degrees). Trust the map only when that is
small. The recorded corridors are drawn on top.

## Refining the detector tool coordinates

With an attenuated direct beam on the detector, the spot position (pixels,
from `jf.live`) under a few robot moves gives the tool coordinates and
jfview's geometry:

| measurement | gives |
|---|---|
| γ = δ = 0 | the spot S₀: jfview's `center` |
| small γ, δ steps | orientation of the pixel axes against tool x/y, and the sample–sensor distance D (spot moves by D·tan step) |
| rz_det scan, at a small γ offset | the pixel C where the tool axis pierces the sensor: the spot circles around it |
| rx_det **or** ry_det scan | h, the distance of the sensor plane from the tool point along tool z |

The tilt scan does not need large angles. Rotating by α about tool x through
the tool point moves the spot along tool y by b/cos α + h·tan α. h enters at
first order through tan α, and ±α separates it from the offset b. At ±8°, 1 mm
of h moves the spot by about 2 px. Choose whichever of rx_det and ry_det is
free of collisions.

The rz scan is done with a small γ offset because at γ = δ = 0 the beam runs
along the tool axis: the spot would not move, whatever the tool x/y. The x/y
correction is "make the tool axis pierce the sensor at a chosen reference pixel
instead of C". The tool's x/y have no meaning without that reference pixel. A
difference between S₀ and C means the beam passes beside the frame axis. That
is a frame error, not a tool error, and is reported separately.

```python
tc = rob.tool_calibration(jf.live)                 # at gamma = delta = 0, rotations 0
tc.measure_zero()
tc.gamma_delta_steps(step=1.0)
tc.rz_scan([-30, -15, 0, 15, 30], gamma=1.5)
tc.tilt_scan("rx_det", [-8, -4, 0, 4, 8])          # or "ry_det"
tc.result(reference=(515, 257))                    # proposed tool coordinates, nothing applied
rob.config.tool_coordinates([...])                 # apply after checking
jf.live.set_geometry(center=..., distance=...)     # values printed by result()
```

Each step moves with `rob.move` (remote safety, preview and power handling
apply) and goes back to where it started. `tc.measurements` keeps every spot
with its pose. `eco.robots.tool_calibration.SimulatedDetector` produces spots
for a known tool error, for a dry run: the tests recover such an error to
0.2 mm.

Other methods, when the direct beam is not an option: a powder calibrant
(e.g. LaB6 or Si with pyFAI) gives distance, beam centre and tilts per pose
from the rings. Fitting the tool to several such poses gives the same
quantities without a direct beam on the sensor.
