# Robot: remote-motion safety

> **Draft.** Describes the robot server in this repository
> (`eco.bernina_robot_server`, driver `eco.robots`). A server started from an
> older version behaves differently in the points listed under
> [Older servers](#older-servers).

The Bernina detector arm (Stäubli TX200) can be moved from eco without anyone
at the pendant. That is what makes scans over gamma and delta possible. It
also means that a typo in a command can drive a two-metre arm with a
detector on it through the hutch.

The controller's own protections still apply: joint limits, speed limits and
the hardware safety chain. eco adds one rule on top of them for **remote**
mode. **In remote mode the arm only makes motions that an operator has driven
by hand before.** Driving it once, at the pendant, records a *corridor*.
Afterwards eco may move the arm anywhere within that corridor by itself.

This page explains how that rule decides, how to record a corridor, and what
the rule does not cover.

## Working modes

The working mode is set with the keyswitch on the controller, not from eco.
The server reads it about once a second.

| Keyswitch | Whitelist check | Recording corridors |
|---|---|---|
| `manual` | no; the operator holds the enabling switch for every motion | **yes**, only here |
| `test`, `local` | no | refused |
| `remote` | **yes**, every joint, cartesian and spherical motion | refused |

When the keyswitch turns to `remote`, the server switches the controller user
profile to `remote`. When it turns away, the server switches the profile back
to `default`. Moves of the linear axis (`z_lin`, `z_lin_fix`) are not covered
by the whitelist; the controller checks them itself.

## Trying it without hardware

The whole mechanism runs against the simulated controller, so it can be
tried in any Python session:

```python
from eco.robots import connect_bernina_robot, RemoteMotionRefused

robot = connect_bernina_robot(simulated=True)   # stores nothing on disk
robot.setup()
robot.update()
controller = robot.link.transport               # the simulated controller
gamma = robot.spherical_pos["gamma"]

controller.turn_keyswitch("manual")
robot.update_env()                       # the server polls this every second
robot.record_motion(gamma=gamma + 10)    # "driven by hand": a corridor

controller.turn_keyswitch("remote")
robot.update_env()
robot.general_motion(gamma=gamma + 5)    # inside the corridor: moves
try:
    robot.general_motion(gamma=gamma + 20)   # outside: refused
except RemoteMotionRefused as error:
    print(error)
```

In an eco session the same goes through the robot server:
`rob.record_motion(gamma=...)`, `rob.move(gamma=...)`, `rob.gamma.mv(...)`.

## What the check decides

![Decision before a motion is queued: keyswitch, override, queued motions, matching recordings, then start and target near a recorded sample](images/robot_safety_decision.svg)

A requested motion is allowed when **one** recording of the same coordinate
system (joint, cartesian or spherical) passes both of these tests:

* **Same frame and same tool.** The frame's and the tool's transformation
  must be within 1 mm / 1 deg on all six components, and, for recordings
  made since the names are stored, the frame and tool names must be equal.
  A corridor recorded with one detector says nothing about another one.
  Joint recordings skip this test, because joint angles do not depend on
  frame or tool.
* **Start and target are both near the recorded path.** Each must be within
  the tolerances below of *some* sample of the recording. All axes are
  compared at once, and angles are compared modulo 360 deg.

The *start* is where the arm will actually start. If a motion of the same
coordinate system is still queued, that is the end of the queued motion,
not the arm's position right now. A motion of another coordinate system that
is still queued cannot be checked this way, so the new motion is refused
until the queued one has ended.

A refused motion moves nothing. `rob.move(...)` and motor writes such as
`rob.gamma.mv(...)` then raise an error that gives the reason.

### Tolerances

| Coordinate system | Tolerance per axis |
|---|---|
| spherical | `r` ±50 mm; `gamma`, `delta` ±1 deg; `rx_det`, `ry_det`, `rz_det` ±1 deg |
| cartesian | `x`, `y`, `z` ±1 mm; `rx`, `ry`, `rz` ±1 deg |
| joint | `j1` … `j6` ±1 deg |

These are stored with the server's persisted state (`remote_allowed_deltas`).
A stored file without the detector rotations uses the defaults for them.

The figures below show what this means for one recording. They are computed
by the server's own code (`scripts/make_robot_safety_figures.py`), not drawn
by hand. A corridor was recorded from (gamma, delta) = (20, 5) to (60, 15) at
r = 3000 mm, and every target in the plane was then checked with the arm at
the start of the corridor:

![Allowed targets form a band about 2 deg wide around the recorded path; a target 4 deg off it or 6 deg beyond its end is refused](images/robot_safety_corridor.svg)

![Close up: the allowed region is the union of ±1 deg boxes around each recorded sample](images/robot_safety_zoom.svg)

## Recording a corridor

```python
rob.record_motion(gamma=40, delta=10)       # spherical
rob.record_motion(t_det=2500)               # radial
rob.record_motion(y=120)                    # cartesian, in the active frame
rob.record_motion(j1=-30)                   # joint
```

1. Turn the keyswitch to **manual** and select the frame and tool the remote
   motions will use. A recording only counts for that frame and tool.
2. Run `rob.record_motion(...)` with the target. The command plans the
   motion, then waits while the operator holds the enabling switch on the
   pendant and the arm drives along. No other motion is accepted until it
   ends. `rob.stop()` from any session aborts it.
3. Once the arm **has arrived at the target** (within 1 mm / 0.5 deg), the
   planned path is stored: about 100 samples, with the frame, the tool and
   their names. If the motion ended earlier, for example because the
   enabling switch was released, nothing is stored and the command says so.
   Repeat it then.

The stored path is the controller's own interpolation of the motion that was
just driven, not a measurement of it. Spherical motions are interpolated in
cartesian coordinates and converted back.

`rob.reset_recorded_motions()` removes all recordings.
`rob.reset_recorded_motions(index=i, motion="spherical")` removes one.

## Overriding the check

`rob.set_override_remote_safety(True)` turns the check off: every remote
motion is then allowed. This is the operator's decision, for example while
corridors for a new geometry are being recorded. The server logs and
broadcasts the change. `rob.set_override_remote_safety(False)` (or
`rob.config.override_remote_safety(False)`) turns the check on again.

Switching the override **on** needs a password (robot server 1.2.0 and
later). `rob.set_override_remote_safety(True)` asks for it without echoing it,
and sends it only in the body of `POST /api/override_remote_safety`. The
server compares it with a salted scrypt hash, by default in
`~/.eco/robot_override_password.json` of the server's account (mode 0600,
setting `override_password_file`), so neither the repository nor the shared
configuration contains the password. After five wrong attempts in ten
minutes, switching on is refused for ten minutes. Without a hash file the
override cannot be switched on remotely at all. To set or change the
password, on the server host as the server's account:

```bash
eco-robot-server set-override-password          # asks twice
eco-robot-server set-override-password status   # is one set?
```

The robot's override flag is read-only, and `/eval` refuses private
attributes and attribute or item assignments, so an eval statement cannot
switch it on behind the password check. Starting the server with
`--override-remote-safety` still starts it with the check off: that needs
the server's account on the server host anyway.

## The detector rotations `rx_det`, `ry_det`, `rz_det`

In spherical coordinates the tool point sits at distance `t_det` (`r`) in
the direction (gamma, delta), with the tool's +z axis pointing away from the
sample and its x axis horizontal. `rx_det`, `ry_det` and `rz_det` add a
rotation about the tool's own x, y and z axes, about that same point. All
three at zero is the plain pointing orientation. They are part of the
spherical coordinate system, so for the whitelist:

* A spherical recording stores them along with r, gamma and delta.
* A recording from before they existed (three numbers per sample) only
  covers motions where the start and the target both have no detector
  rotation (within ±1 deg).

## What the check does not cover

* **Only the two ends are checked, not the path between them.** The
  controller interpolates between start and target itself. A recording that
  passes near both ends is taken as evidence that the corridor between them
  has been driven. For a motion of the same coordinate system along the same
  corridor, this holds. A cartesian straight line between two points of a
  curved recording can leave the corridor.
* **It does not know about anything that moved since.** A sample
  environment, a new detector mount or another device in the hutch is not
  part of the recording. Record again when the setup changes.
* **It does not replace the controller's protections.** Collision
  avoidance, limits and the safety chain are the controller's.
* **Near delta = ±90 deg** gamma and the detector roll `rz_det` turn into the
  same rotation, and the conversion picks one of the equivalent values. Avoid
  recording corridors through the pole.

## Older servers

Versions of the robot server before December 2026 differ in ways that
matter for safety:

* A refused remote motion was not reported. `rob.move(...)` returned
  normally and the arm stayed where it was. The only trace was a message
  printed in the session.
* `record_motion` stored the path whether or not the arm had reached the
  target, and also when it ran outside manual mode. On such a server,
  record only in manual mode, and only motions that are driven to the end.
* Recordings stored no frame or tool names, and a path crossing gamma =
  ±180 deg did not match.
* There were no detector rotations.

The server's `/version` answers `1.1.0` or later from the version described
here on; older servers answer `1.0.0`.
