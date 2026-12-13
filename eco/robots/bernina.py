"""The Bernina detector arm -- the port of pshell's ``RobotBernina.py``.

A Stäubli TX200 hangs from the ceiling on a linear rail and carries a Jungfrau
detector. On top of the generic driver this module adds:

* **Spherical detector coordinates** (r, gamma, delta) -- see
  :mod:`eco.robots.kinematics`. A spherical move is decomposed into a radial
  ``movel`` followed by a ``movec`` along the sphere, so the detector sweeps an
  arc at constant distance instead of cutting a chord through the sample.
* **Frame/tool hierarchy** -- the dotted paths clients display and select.
* **The remote-motion whitelist** -- in ``remote`` working mode the arm will
  only execute a motion whose start *and* end lie on a trajectory an operator
  previously drove by hand with the pendant. See :meth:`remote_allowed`.
* **Motion simulation** -- interpolated poses obtained from the controller's
  own kinematics, used to preview a move in the URDF viewer before running it.
"""

from __future__ import annotations

import logging
import time

import numpy as np

from .kinematics import DET_AXES, cart2sph, deg2rad, rad2deg, sph2cart, wrap_angle
from .motors import (
    CartesianMotor,
    JointMotor,
    LinearAxisMotor,
    SphericalMotor,
)
from . import tree
from .persistence import JsonValue
from .protocol import Val3Error
from .staeubli import (
    CARTESIAN_AXES,
    JOINT_AXES,
    RobotError,
    RobotState,
    StaeubliRobot,
)

logger = logging.getLogger(__name__)

PVBASE = "SARES20-ROB:"

DESC_FAST = DESC_SLOW = "mNomSpeed"
DESC_DEFAULT = DESC_FAST

DEFAULT_ROBOT_POLLING = 0.2      # s; pshell said 200 ms
DEFAULT_SPEED = 100

#: Spherical detector coordinates: the tool point at (r, gamma, delta), and the
#: detector rotation about the tool's own axes on top of the pointing
#: orientation (see eco.robots.kinematics).
SPHERICAL_POSITION_AXES = ["r", "gamma", "delta"]
SPHERICAL_AXES = SPHERICAL_POSITION_AXES + list(DET_AXES)
#: Axes compared modulo 360 deg when matching a recorded trajectory.
ANGULAR_AXES = {"gamma", "delta", "rx", "ry", "rz", *DET_AXES}
#: How close the arm must end to the target of record_motion() before the
#: recording is stored: mm for lengths, deg for angles.
RECORDING_REACHED_TOLERANCE = {"length": 1.0, "angle": 0.5}
#: ``z_lin_fix`` is the same rail as ``z_lin``, moved by Z-Fix: the arm
#: compensates so that the tool keeps its pose in the lab.
LINEAR_AXES = ["z_lin", "z_lin_fix"]
ZFIX_AXES = ["z_lin_fix"]

#: VAL3 task of a Z-Fix move (comTcp ``zfix_move``/``zfix_sync``).
ZFIX_TASK = "ZFix"
#: ``tcp_ret`` of the ZFix task (VAL3 ``zFixMove``/``zFixResync``).
ZFIX_RET = {
    1: "done",
    -1: "robot not powered",
    -2: "stopped on request (tool back at its start pose)",
    -3: "target outside [5, 3912] mm",
    -4: "speed setting not taken over by the linear axis PLC",
    # Since VAL3 zFixMove resets the queue itself; before, -5 meant the
    # queue was not empty.
    -5: "arm not at rest 2 s after discarding the stored motions",
    -6: "target not reachable",
    -7: "rail stalled",
    -8: "linear axis error",
    -9: "tool deviation above n_zFixMaxDev",
    -10: "resync refused (no anchor, other tool, or anchor too far away)",
    -11: "ZFix task stopped with a runtime error",
    -12: "arm halted (Move key released or jog mode); use zfix_sync()",
}


def zfix_message(ret):
    return f"Z-Fix {ZFIX_RET.get(ret, 'ended with unknown code')} ({ret})"

#: Dotted parent chains, used to present a frame/tool as a path. A bare symbol
#: that appears in one of these expands to everything up to and including it.
#: The fallback when no ``tree_file`` is configured; mirrors
#: ``bernina_robot_server/example_config/frame_tool_tree.json``.
FRAME_HIERARCHY = [
    "world.f_SwissFELCoord.f_ESBWorld.f_linearAxis." + leaf
    for leaf in ("f_direct.", "f_2mRad.", "f_4mRad.", "f_6mRad.", "f_8mRad.")
] + [
    "t_Flange." + leaf
    for leaf in ("t_onFlange01.", "t_onFlange02.", "t_onFlange03.")
] + [
    "t_Flange.t_Adapter." + leaf
    for leaf in ("t_onAdapter01.", "t_onAdapter02.", "t_onAdapter03.")
] + [
    "t_Flange.t_Adapter.t_Collision." + leaf
    for leaf in ("t_onCollision01.", "t_onCollision02.", "t_onCollision03.",
                 "t_JF01T03det_v.t_JF01T03_ver.",
                 "t_JF01T03det_h.t_JF01T03_hor.",
                 "t_JF07T32det.t_JF07T32.",
                 "t_JF__T01det_v.t_JF__T01_ver.",
                 "t_JF__T01det_h.t_JF__T01_hor.")
]

DEFAULT_REMOTE_ALLOWED_DELTAS = {
    "spherical": {"r": 50.0, "gamma": 1.0, "delta": 1.0,
                  "rx_det": 1.0, "ry_det": 1.0, "rz_det": 1.0},
    "cartesian": {"x": 1.0, "y": 1.0, "z": 1.0, "rx": 1.0, "ry": 1.0, "rz": 1.0},
    "joint": {f"j{i}": 1.0 for i in range(1, 7)},
}
#: Tolerance on each of the six frame/tool transformation components when
#: matching a recorded trajectory. The original reused the *motion* deltas
#: here, which for spherical meant three tolerances for six components -- so
#: rx/ry/rz of the frame were silently never compared. See remote_allowed().
DEFAULT_TRSF_TOLERANCE = [1.0, 1.0, 1.0, 1.0, 1.0, 1.0]

#: Shape of one coordinate system's recording store. Built by a factory, never
#: shared: the original wrote
#:     temp = {"frame": Array([]), ...}
#:     {"spherical": temp, "cartesian": temp, "joint": temp}
#: i.e. all three coordinate systems aliased ONE dict holding ONE set of lists.
#: Appending a spherical recording therefore also registered it as a cartesian
#: and a joint one; after the next JSON round trip those became three real
#: copies, so a 3-column spherical path ended up being range-checked against
#: 6-element joint coordinates. See remote_allowed() for the guard.
def empty_recording():
    return {"frame": [], "tool": [], "pos": [], "frame_name": [],
            "tool_name": []}


class RemoteMotionRefused(RobotError):
    """A motion was not started: not covered by a recording, not reachable,
    or otherwise refused before anything moved."""

#: Points per interval when densifying a recorded trajectory.
RECORDING_INTERPOLATION = 10


def _empty_recordings():
    return {kind: empty_recording()
            for kind in ("spherical", "cartesian", "joint")}


class BerninaRobot(StaeubliRobot):

    def __init__(self, name="robot", link=None, adjustables_path=None,
                 override_remote_safety=False, value_factory=JsonValue,
                 tree_file=None, **kwargs):
        self._value_factory = value_factory
        self._adjustables_path = adjustables_path
        self.tree_file = tree_file
        self.tree = self._load_tree()
        self.tree_missing = {kind: [] for kind in tree.KINDS}

        tool = self._value("tool", "t_JF01T03_ver")
        frame = self._value("frame", "f_4mRad")
        super().__init__(name=name, link=link, tool=tool, frame=frame,
                         default_desc=DESC_DEFAULT,
                         default_speed=DEFAULT_SPEED,
                         polling_interval=DEFAULT_ROBOT_POLLING, **kwargs)
        self._tool_persistent = self._value("tool_persistent", "t_JF01T03_ver")
        self._frame_persistent = self._value("frame_persistent", "f_4mRad")

        self._override_remote_safety = bool(override_remote_safety)
        self.last_remote_motion = "None"
        self.spherical_pos = {}
        self.cartesian_destination = None
        self.spherical_destination = None
        self.linear_axis_destination = None
        self.joint_destination = None

        self.remote_allowed_recorded = self._value(
            "remote_allowed", _empty_recordings()
        )
        self.remote_allowed_deltas = self._value(
            "remote_allowed_deltas", DEFAULT_REMOTE_ALLOWED_DELTAS
        )
        self.trsf_tolerance = list(DEFAULT_TRSF_TOLERANCE)
        #: Why the last motion request returned False (None: it did not).
        self.last_refusal = None
        #: (group, pose) a queued motion will end at, while one is queued:
        #: the start of the next motion for the remote check.
        self._queued_end = None

        for group in ("cartesian", "spherical", "joint", "linear_axis"):
            self.motor_groups[group] = {}
            self.motors_enabled[group] = False

    def _value(self, name, default):
        if self._value_factory is JsonValue:
            return JsonValue(name=name, default_value=default,
                             base_path=self._adjustables_path)
        return self._value_factory(name=name, default_value=default)

    # ------------------------------------------------------------ hierarchy

    def _load_tree(self):
        if self.tree_file:
            return tree.load(self.tree_file)
        return tree.from_chains(FRAME_HIERARCHY)

    def get_frame_tree(self, frame):
        """Expand a bare frame/tool symbol to its dotted path."""
        kind = "tools" if str(frame).startswith("t_") else "frames"
        return tree.path_of(self.tree, kind, frame)

    def check_tree(self):
        """Probe every symbol of the tree on the controller.

        The tree file is the source of truth for what users are offered; this
        only flags entries the VAL3 program does not (or no longer) define, so
        they can be shown as missing and refused, instead of failing halfway
        through a tool change.
        """
        missing = {kind: [] for kind in tree.KINDS}
        for kind in tree.KINDS:
            for name in tree.names(self.tree, kind):
                try:
                    self.link.get_trsf(name + ".trsf")
                except Val3Error:
                    missing[kind].append(name)
                    logger.warning("%s %s in the tree is not defined on the "
                                   "controller", kind[:-1], name)
        self.tree_missing = missing
        return missing

    def get_tree(self):
        """The tree as broadcast to clients."""
        return {
            "frames": self.tree["frames"],
            "tools": self.tree["tools"],
            "missing": self.tree_missing,
            "source": self.tree_file or "built-in",
        }

    def reload_tree(self):
        """Re-read the tree file, re-check it, and re-broadcast it."""
        self.tree = self._load_tree()
        self.check_tree()
        self.emit("tree", self.get_tree())
        return self.get_tree()

    def _checked_symbol(self, kind, name):
        """Bare symbol of ``name``, refused unless it is a usable tree entry."""
        name = tree.bare(name)
        known = tree.names(self.tree, kind)
        if name not in known:
            raise RobotError(f"{name!r} is not in the {kind[:-1]} tree "
                             f"({self.tree_file or 'built-in'}); valid: {known}")
        if name in self.tree_missing.get(kind, []):
            raise RobotError(f"{name!r} is in the {kind[:-1]} tree but not "
                             f"defined on the controller")
        return name

    def set_tool(self, tool, validate=True):
        # Validated before anything is written: the generic set_tool persists
        # the value first, so a typo used to end up in tool_persistent.
        if validate:
            tool = self._checked_symbol("tools", tool)
        return super().set_tool(tool)

    def set_frame(self, frame, name=None, change_default=True, validate=True):
        if validate and change_default:
            frame = self._checked_symbol("frames", frame)
        return super().set_frame(frame, name=name, change_default=change_default)

    # ---------------------------------------------------------- coordinates

    def get_spherical_pos(self, frame=None, return_dict=True):
        current = self.get_cartesian_pos(frame=frame, return_dict=True)
        return self.cart2sph(return_dict=return_dict, with_det=True, **current)

    def update_spherical_pos(self):
        if self.cartesian_pos:
            self.spherical_pos = self.cart2sph(return_dict=True, with_det=True,
                                               **self.cartesian_pos)

    def sph2cart(self, r=None, gamma=None, delta=None, return_dict=True, **kwargs):
        return sph2cart(r=r, gamma=gamma, delta=delta,
                        return_dict=return_dict, **kwargs)

    def cart2sph(self, x=None, y=None, z=None, return_dict=True, **kwargs):
        # On the y axis gamma is undefined; fall back to the live ry readback
        # as the original did, but without the KeyError when no poll has landed.
        kwargs.setdefault("ry_fallback", self.cartesian_pos.get("ry", 0.0))
        return cart2sph(x=x, y=y, z=z, return_dict=return_dict, **kwargs)

    def deg2rad(self, angles):
        return deg2rad(angles)

    def rad2deg(self, angles):
        return rad2deg(angles)

    def get_linear_axis_pos(self, return_dict=True):
        value = self.link.get_float("n_actPosLinAx")
        if not return_dict:
            return value
        return {name: value for name in LINEAR_AXES}

    def get_spherical_destination(self, tool=None, frame=None):
        return self.get_spherical_pos(frame=frame)

    def on_positions_updated(self):
        # z_lin_fix is the same rail; clients read it from the position dict.
        if "z_lin" in self.linear_axis_pos:
            for name in ZFIX_AXES:
                self.linear_axis_pos[name] = self.linear_axis_pos["z_lin"]
        self.update_spherical_pos()

    def on_environment_updated(self):
        self.update_spherical_pos()

    def positions(self):
        pos = super().positions()
        pos.update(self.spherical_pos)
        return pos

    def check_calculations(self):
        """Cross-check the local kinematics against the controller's own."""
        spherical = self.get_spherical_pos()
        calculated = self.sph2cart(**spherical)
        actual = self.get_cartesian_pos(return_dict=True)
        return {k: actual[k] - calculated[k] for k in calculated}

    def check_software_limits(self, j1=0, j2=0, j3=0, j4=0, j5=0, j6=0) -> bool:
        with self.link.transaction():
            self.link.set_jnt([j1, j2, j3, j4, j5, j6], name="tcp_j")
            self.link.evaluate("tcp_b=isInRange(tcp_j)")
            return self.link.get_bool(name="tcp_b")

    def point_reachable(self, point, tool=None, verbose=True) -> bool:
        tool = self.tool() if tool is None else tool
        # pointToJoint(tool, jInitial, point, jResult&): start from the current
        # joints, write the solution into the scratch tcp_j. Passing an
        # undeclared `j` relied on $exec resolving comTcp's local variable.
        reachable = self.link.eval_bool(
            f"pointToJoint({tool},herej(),{point},tcp_j)"
        )
        if verbose and not reachable:
            self.emit("motion", "Point is not in range")
            logger.warning("point %s is not in range", point)
        return reachable

    # ------------------------------------------------------- interpolation

    def get_movel_interpolation(self, fraction, coordinates="joint",
                                idx_pnt1=0, idx_pnt2=1):
        """Pose at ``fraction`` along the straight line between two scratch points.

        ``coordinates`` is "joint" or "cartesian"; 0 is the start, 1 the end.
        Computed by the controller, so it reflects the real kinematics.
        """
        raw = self.link.execute("get_movel_interpolation", fraction, coordinates,
                                idx_pnt1, idx_pnt2)
        return [float(v.strip()) for v in raw[:6]]

    def get_movec_interpolation(self, fraction, coordinates="joint"):
        """Pose at ``fraction`` along the arc through scratch points 1, 2, 3."""
        raw = self.link.execute("get_movec_interpolation", fraction, coordinates)
        return [float(v.strip()) for v in raw[:6]]

    def reset_motion_queue(self, joint=None):
        super().reset_motion_queue(joint)
        self._queued_end = None

    def _refuse(self, reason):
        """Record and announce why a motion is not started; returns False."""
        self.last_refusal = reason
        self.emit("motion", reason)
        logger.warning("motion refused: %s", reason)
        return False

    def _queued(self, group, pose):
        """Remember where the motion just queued ends (see _queued_end)."""
        self._queued_end = (group, dict(pose))

    # ------------------------------------------------------ remote safety

    @property
    def override_remote_safety(self) -> bool:
        """True while the recorded-trajectory whitelist is disabled.

        Read-only: switching it on needs the override password and goes
        through the server's POST /api/override_remote_safety (in eco:
        rob.set_override_remote_safety(True)). The /eval interface cannot
        reach the private setter (eco.bernina_robot_server.commands).
        """
        return self._override_remote_safety

    def set_override_remote_safety(self, value):
        """Switch the whitelist override off. Switching it on is refused
        here: it needs the password (see override_remote_safety)."""
        if value:
            raise PermissionError(
                "Switching the remote safety override on needs the password: "
                "in eco, use rob.set_override_remote_safety(True).")
        return self._set_override_remote_safety(False)

    def _set_override_remote_safety(self, value):
        """Disable (True) or re-enable (False) the recorded-trajectory
        whitelist. Not reachable from /eval; the server calls it after
        checking the password."""
        was = self._override_remote_safety
        self._override_remote_safety = bool(value)
        if was and not self._override_remote_safety:
            logger.warning("remote motion safety whitelist re-enabled for %s",
                           self.name)
            self.emit("motion", "Remote motion safety check is active again.")
        if self._override_remote_safety:
            logger.warning("remote motion safety whitelist DISABLED for %s",
                           self.name)
            self.emit("motion",
                      "Remote motion safety check has been OVERRIDDEN. Every "
                      "remote motion is now permitted regardless of recorded "
                      "trajectories.")
        return self.override_remote_safety

    def reset_recorded_motions(self, index=None, motion=None):
        if index is None or motion is None:
            self.remote_allowed_recorded(_empty_recordings())
            return "removed all recorded motions"
        recorded = self.remote_allowed_recorded()
        for key in ("pos", "tool", "frame", "frame_name", "tool_name"):
            # The original wrote `.pop[index]` (subscript, not call) here,
            # which raised TypeError for every single-motion removal.
            values = recorded[motion].get(key)
            # Recordings made before names were stored have no name lists.
            if values and len(values) > index:
                values.pop(index)
        self.remote_allowed_recorded(recorded)
        return f"removed recorded {motion} motion with index {index}"

    def _axes_for(self, motion):
        return {"cartesian": CARTESIAN_AXES, "spherical": SPHERICAL_AXES,
                "joint": JOINT_AXES}[motion]

    def remote_allowed(self, from_coordinates, to_coordinates, frame_trsf,
                       tool_trsf, motion, frame_name=None,
                       tool_name=None) -> bool:
        """Is this motion covered by a hand-recorded trajectory?

        A motion is permitted when some recorded trajectory -- taken with a
        matching frame and tool -- passes within ``remote_allowed_deltas`` of
        *both* the start and the target pose. That is deliberately weaker than
        "the whole path is recorded": the controller interpolates between the
        two poses itself, and a recorded trajectory that brackets both ends is
        the practical evidence the operator has driven that corridor by hand.

        Deviations from the pshell version, both bugs there:

        * Frame/tool components are compared against
          :attr:`trsf_tolerance` (6 values) rather than against the *motion*
          deltas. For spherical motions the original supplied only three
          tolerances for six components, so a recorded trajectory matched
          regardless of the frame's rx/ry/rz.
        * Joint motions skip frame/tool matching entirely. The original passed
          ``frame_trsf=None`` for joint motions and then subtracted it from an
          array, so any joint motion with a recording present raised TypeError,
          and with no recording present was simply always refused.

        Further rules of this version:

        * Angles (gamma, delta, rx/ry/rz, the detector rotations) are compared
          modulo 360 deg, so a recording across gamma = +-180 still matches.
        * Recordings store the frame and tool *names* as well; where present,
          they must match too (two tools can share the local trsf).
        * A spherical recording from before the detector rotations has three
          columns. It only covers motions whose start and target both have
          (near) zero detector rotation, which is the only thing it shows.
        """
        if self.override_remote_safety:
            return True
        axes = self._axes_for(motion)
        start = np.array([from_coordinates.get(k, 0.0) for k in axes],
                         dtype=float)
        target = np.array([to_coordinates.get(k, 0.0) for k in axes],
                          dtype=float)
        # Deltas files written before the detector rotations lack them.
        stored = self.remote_allowed_deltas().get(motion, {})
        defaults = DEFAULT_REMOTE_ALLOWED_DELTAS[motion]
        deltas = np.array([stored.get(k, defaults[k]) for k in axes],
                          dtype=float)
        angular = np.array([k in ANGULAR_AXES for k in axes])

        recorded = self.remote_allowed_recorded().get(motion) or empty_recording()
        positions = recorded.get("pos") or []
        if not positions:
            return False
        frames = recorded.get("frame") or [None] * len(positions)
        tools = recorded.get("tool") or [None] * len(positions)
        frame_names = recorded.get("frame_name") or []
        tool_names = recorded.get("tool_name") or []
        trsf_tol = np.array(self.trsf_tolerance, dtype=float)

        for i, (trajectory, rec_frame, rec_tool) in enumerate(
                zip(positions, frames, tools)):
            if motion != "joint":
                if not self._trsf_matches(rec_frame, frame_trsf, trsf_tol):
                    continue
                if not self._trsf_matches(rec_tool, tool_trsf, trsf_tol):
                    continue
                if (frame_name is not None and i < len(frame_names)
                        and frame_names[i] not in (None, frame_name)):
                    continue
                if (tool_name is not None and i < len(tool_names)
                        and tool_names[i] not in (None, tool_name)):
                    continue
            path = np.asarray(trajectory, dtype=float)
            n = len(axes)
            if (motion == "spherical" and path.ndim == 2
                    and path.shape[1] == len(SPHERICAL_POSITION_AXES)):
                # A recording without detector rotation: it covers only
                # motions without one.
                n = len(SPHERICAL_POSITION_AXES)
                rest = slice(n, None)
                if not (np.all(np.abs(start[rest]) < deltas[rest])
                        and np.all(np.abs(target[rest]) < deltas[rest])):
                    continue
            if path.ndim != 2 or path.shape[1] != n:
                logger.warning("skipping recorded %s trajectory of shape %s "
                               "(expected (N, %d))", motion, path.shape, n)
                continue
            near_start = self._near(path, start[:n], deltas[:n], angular[:n])
            near_target = self._near(path, target[:n], deltas[:n], angular[:n])
            if near_start and near_target:
                return True
        return False

    @staticmethod
    def _near(path, pose, deltas, angular) -> bool:
        """Is some sample of `path` within `deltas` of `pose` on every axis?"""
        diff = path - pose
        diff[:, angular] = (diff[:, angular] + 180.0) % 360.0 - 180.0
        return bool(np.all(np.abs(diff) < deltas, axis=1).any())

    @staticmethod
    def _trsf_matches(recorded, current, tolerance) -> bool:
        if recorded is None or current is None:
            # Nothing recorded to compare against: do not use it as evidence.
            return False
        return bool(np.all(np.abs(np.asarray(recorded, dtype=float)
                                  - np.asarray(current, dtype=float)) < tolerance))

    def _assert_remote_allowed(self, current, target, motion, frame=None,
                               tool=None):
        """Returns True when the move may proceed.

        The start checked is where the arm will actually start: the end of a
        still-queued motion if there is one, else the current pose. A queued
        motion of another coordinate system cannot be expressed in this one,
        so the new motion is refused until it has ended.
        """
        if self.working_mode != "remote":
            return True
        if self.override_remote_safety:
            return True
        if self.empty:
            self._queued_end = None
        start = current
        if self._queued_end is not None:
            group, end = self._queued_end
            if group != motion:
                return self._refuse(
                    f"A {group} motion is still queued; in remote mode a "
                    f"{motion} motion can only be checked once it has ended. "
                    "Wait for it, or stop it with rob.stop().")
            start = end
        frame_trsf = self.link.get_trsf(frame + ".trsf") if frame else None
        tool_trsf = self.link.get_trsf(tool + ".trsf") if tool else None
        if self.remote_allowed(start, target, frame_trsf=frame_trsf,
                               tool_trsf=tool_trsf, motion=motion,
                               frame_name=frame, tool_name=tool):
            return True
        return self._refuse(
            "Requested remote motion is not in recorded trajectories. "
            "Use rob.record_motion(*args) to record the motion in manual "
            "working mode first.")

    # ------------------------------------------------------------- motions

    def _dispatch_motion(self, kwargs):
        """Pick the coordinate system from the keywords, refusing a mix."""
        matches = {
            "joint": any(k in kwargs for k in JOINT_AXES),
            "cartesian": any(k in kwargs for k in CARTESIAN_AXES),
            "spherical": any(k in kwargs for k in SPHERICAL_AXES),
        }
        chosen = [name for name, hit in matches.items() if hit]
        if len(chosen) != 1:
            self.emit("motion",
                      "\nNo unique coordinate system found for these motions, "
                      "use only unique keywords out of:\n"
                      f" {JOINT_AXES}\n {CARTESIAN_AXES}\n {SPHERICAL_AXES}.")
            return None, None
        name = chosen[0]
        return name, {"joint": self.move_joint,
                      "cartesian": self.move_cartesian,
                      "spherical": self.move_spherical}[name]

    def general_motion(self, **kwargs):
        """Move in whichever coordinate system the keywords name, and wait."""
        self.assert_no_zfix()
        self.reset_motion()
        name, move = self._dispatch_motion(kwargs)
        if move is None:
            return None
        # Force the next pseudo-motor write to be treated as a coordinate
        # system change, so it re-seeds instead of coalescing onto this move.
        self.last_remote_motion = "recording"
        self.last_refusal = None
        if move(sync=True, **kwargs) is False:
            # Before, this returned True: a refused remote motion looked like
            # a completed one to every client, and nothing had moved.
            raise RemoteMotionRefused(self.last_refusal or "motion refused")
        return True

    def move_cartesian(self, x=None, y=None, z=None, rx=None, ry=None, rz=None,
                       tool=None, frame=None, desc=None, sync=False,
                       simulate=False, coordinates="joint"):
        """Straight-line motion in cartesian coordinates.

        ``simulate=True`` returns 11 interpolated poses (in ``coordinates``,
        "joint" or "cartesian") from the controller instead of moving.
        """
        if not simulate:
            self.assert_no_zfix()
        frame = self.frame() if frame is None else frame
        tool = self.tool() if tool is None else tool
        desc = self.default_desc if desc is None else desc
        self.set_frame(frame, name="tcp_f_spherical", change_default=False)

        current = self.get_cartesian_pos(frame=frame, return_dict=True)
        target = {"x": x, "y": y, "z": z, "rx": rx, "ry": ry, "rz": rz}
        target = {k: (current[k] if v is None else v) for k, v in target.items()}

        # `& (~simulate)` in the original was a bitwise not on a bool: ~False
        # is -1 and ~True is -2, both truthy, so the safety check also ran on
        # simulated moves -- and refused them in remote mode.
        if not simulate and not self._assert_remote_allowed(
            current, target, "cartesian", frame=frame, tool=tool
        ):
            return False

        self.cartesian_destination = target
        with self.link.transaction():
            self.link.set_pnt([current[k] for k in CARTESIAN_AXES],
                              name="tcp_p_spherical[0]")
            self.link.set_pnt([target[k] for k in CARTESIAN_AXES],
                              name="tcp_p_spherical[1]")
            if not self.point_reachable("tcp_p_spherical[1]", verbose=True):
                return self._refuse(f"cartesian target {target} is not "
                                    "reachable; nothing was moved")
            if simulate:
                return [self.get_movel_interpolation(i / 10.0,
                                                     coordinates=coordinates)
                        for i in range(11)]
            self.set_motion_queue_empty(False)
            result = self.movel("tcp_p_spherical[1]", tool=tool, desc=None)
            self._queued("cartesian", target)
        # Wait outside the transaction: inside it the poller is locked out.
        if sync:
            self.wait_end_of_move()
        return result

    def move_spherical(self, r=None, gamma=None, delta=None, tool=None,
                       frame=None, desc=None, sync=False, simulate=False,
                       coordinates="joint", rx_det=None, ry_det=None,
                       rz_det=None):
        """Motion in spherical detector coordinates.

        Decomposed into a radial ``movel`` (change r at constant direction and
        orientation) followed by a ``movec`` along the sphere through a
        mid-point (change gamma/delta, and the detector rotations, at constant
        r). Axes not given keep their current value -- including
        ``rx_det``/``ry_det``/``rz_det``, so a detector rotation survives a
        gamma/delta scan. A change of the detector rotations alone is a
        ``movel`` in place: the tool point does not move.

        Before the detector rotations, a start pose whose orientation did not
        point at the sample made the whole move degrade to one straight
        cartesian move. Every orientation is now a spherical pose with some
        detector rotation, so that fallback is gone.

        Returns False, with the reason in :attr:`last_refusal`, when nothing
        was moved.
        """
        if not simulate:
            self.assert_no_zfix()
        frame = self.frame() if frame is None else frame
        tool = self.tool() if tool is None else tool
        desc = self.default_desc if desc is None else desc
        self.set_frame(frame, name="tcp_f_spherical", change_default=False)

        current_cart = self.get_cartesian_pos(frame=frame, return_dict=True)
        current_sph = self.cart2sph(return_dict=True, with_det=True,
                                    **current_cart)
        requested = {"r": r, "gamma": gamma, "delta": delta, "rx_det": rx_det,
                     "ry_det": ry_det, "rz_det": rz_det}
        target_sph = {k: (current_sph[k] if v is None else float(v))
                      for k, v in requested.items()}
        self.spherical_destination = target_sph

        if not simulate and not self._assert_remote_allowed(
            current_sph, target_sph, "spherical", frame=frame, tool=tool
        ):
            return False

        def cart(sph):
            return self.sph2cart(return_dict=True, **sph)

        # Radial leg: new r, current direction and orientation.
        radial_cart = dict(current_cart)
        radial_cart.update({k: v for k, v in
                            cart(dict(current_sph, r=target_sph["r"])).items()
                            if k in ("x", "y", "z")})
        target_cart = cart(target_sph)
        # Mid-point of the arc: half way in gamma/delta and in the detector
        # rotations (the latter the short way round).
        intermediate_sph = dict(target_sph)
        for k in ("gamma", "delta", *DET_AXES):
            intermediate_sph[k] = current_sph[k] + wrap_angle(
                target_sph[k] - current_sph[k]) / 2
        intermediate_cart = cart(intermediate_sph)
        det_changes = any(abs(wrap_angle(target_sph[k] - current_sph[k])) > 1e-3
                          for k in DET_AXES)

        sim = []
        result = None
        with self.link.transaction():
            self.link.set_pnt([current_cart[k] for k in CARTESIAN_AXES],
                              name="tcp_p_spherical[0]")
            self.link.set_pnt([radial_cart[k] for k in CARTESIAN_AXES],
                              name="tcp_p_spherical[1]")
            self.link.set_pnt([intermediate_cart[k] for k in CARTESIAN_AXES],
                              name="tcp_p_spherical[2]")
            self.link.set_pnt([target_cart[k] for k in CARTESIAN_AXES],
                              name="tcp_p_spherical[3]")
            # Refuse before queueing anything: before, an unreachable target
            # silently skipped the arc after the radial leg had already run.
            for index, what in ((1, "radial"), (3, "target")):
                if not self.point_reachable(f"tcp_p_spherical[{index}]"):
                    return self._refuse(
                        f"spherical {what} pose {target_sph} is not reachable; "
                        "nothing was moved")
            self.cartesian_destination = target_cart

            # --- leg 1: radial, at constant direction ---------------------
            if self.distance_p("tcp_p_spherical[0]",
                               "tcp_p_spherical[1]") > 0.1:
                if simulate:
                    sim += [self.get_movel_interpolation(i / 10.0,
                                                         coordinates=coordinates)
                            for i in range(11)]
                else:
                    self.set_motion_queue_empty(False)
                    result = self.movel("tcp_p_spherical[1]", tool=tool,
                                        desc=None)
                    logger.info("moving radius")

            # --- leg 2: angular, at constant radius -----------------------
            distance = self.distance_p("tcp_p_spherical[1]", "tcp_p_spherical[3]")
            start = 0 if not sim else 1   # skip a duplicated start sample
            if distance > 1 and self.point_reachable("tcp_p_spherical[2]"):
                if simulate:
                    sim += [self.get_movec_interpolation(i / 10.0,
                                                         coordinates=coordinates)
                            for i in range(start, 11)]
                else:
                    self.set_motion_queue_empty(False)
                    result = self.movec("tcp_p_spherical[2]",
                                        "tcp_p_spherical[3]", tool=None,
                                        desc=None)
                    logger.info("moving angle on a circle")
            elif distance > 0.1 or det_changes:
                # Arc too short to define a circle, or only the detector
                # rotation changes: straight there (in place for the latter).
                if simulate:
                    sim += [self.get_movel_interpolation(
                        i / 10.0, coordinates=coordinates,
                        idx_pnt1=1, idx_pnt2=3) for i in range(start, 11)]
                else:
                    self.set_motion_queue_empty(False)
                    result = self.movel("tcp_p_spherical[3]", tool=None,
                                        desc=None)
                    logger.info("moving angle linearly")
            if result is not None:
                self._queued("spherical", target_sph)
        if simulate:
            return sim
        # Both legs are queued; wait outside the transaction, where the poller
        # can run.
        if sync and result is not None:
            self.wait_end_of_move()
        return result

    def move_joint(self, j1=None, j2=None, j3=None, j4=None, j5=None, j6=None,
                   tool=None, desc=None, sync=False, simulate=False,
                   coordinates="joint"):
        """Direct joint-space motion. Simulation is a plain linear ramp."""
        if not simulate:
            self.assert_no_zfix()
        desc = self.default_desc if desc is None else desc
        tool = self.tool() if tool is None else tool
        current = self.get_joint_pos(return_dict=True)
        target = dict(zip(JOINT_AXES, [j1, j2, j3, j4, j5, j6]))
        target = {k: (current[k] if v is None else v) for k, v in target.items()}
        self.joint_destination = target

        if not simulate and not self._assert_remote_allowed(
            current, target, "joint"
        ):
            return False

        if simulate:
            start = np.array([current[k] for k in JOINT_AXES], dtype=float)
            end = np.array([target[k] for k in JOINT_AXES], dtype=float)
            return [(start + (end - start) * i / 10.0).tolist() for i in range(11)]

        with self.link.transaction():
            self.link.set_jnt([target[k] for k in JOINT_AXES], name="tcp_j")
            self.set_motion_queue_empty(False)
            result = self.movej("tcp_j", tool=tool, desc=desc)
            self._queued("joint", target)
        if sync:
            self.wait_end_of_move()
        return result

    def simulate_stored_commands(self):
        """Replay whatever motion the pseudo-motors currently have queued."""
        group = self.last_remote_motion
        if group not in ("cartesian", "spherical", "joint"):
            return None
        motors = self.motor_groups.get(group) or {}
        if not motors:
            return None
        target = next(iter(motors.values())).target_pos
        return {"cartesian": self.move_cartesian,
                "spherical": self.move_spherical,
                "joint": self.move_joint}[group](simulate=True, **target)

    # ---------------------------------------------------------- recording

    def record_motion(self, **kwargs):
        """Drive a motion by hand and add its trajectory to the whitelist.

        Must be run in ``manual`` working mode: the command sets the target,
        then blocks while the operator holds the pendant's dead-man switch and
        drives the arm along. The densified path is appended to
        ``remote_allowed``, and remote motions bracketed by it become legal.

        The path is stored only when the arm has actually arrived at the
        target. Before, it was stored whatever happened: a motion stopped
        half way at the pendant, or one refused outright (record_motion in
        remote mode), whitelisted a corridor nobody had driven.
        """
        if self.working_mode != "manual":
            msg = (f"Current working mode is {self.working_mode}. Change it "
                   f"to manual using the keyswitch to record motions.")
            self.emit("motion", msg)
            raise RobotError(msg)
        self.reset_motion(
            msg="RECORDING TRAJECTORY TO LIST OF ALLOWED REMOTE MOTIONS - "
                "USE HANDHELD TO FINISH MOTION"
        )
        group, move = self._dispatch_motion(kwargs)
        if move is None:
            return None

        if group == "spherical":
            # The controller can only interpolate in joint/cartesian space, so
            # sample in cartesian and convert each sample back to spherical.
            samples = move(simulate=True, coordinates="cartesian", **kwargs)
            path = np.array([
                [v for v in self.cart2sph(return_dict=False, with_det=True,
                                          **dict(zip(CARTESIAN_AXES, sample)))]
                for sample in samples
            ], dtype=float)
        else:
            path = np.array(move(simulate=True, coordinates=group, **kwargs),
                            dtype=float)
        if path.ndim != 2 or len(path) == 0:
            raise RobotError(f"could not plan the {group} motion {kwargs}: "
                             f"{self.last_refusal or 'no path'}")
        dense = self._densify(path, RECORDING_INTERPOLATION)

        self.last_remote_motion = "recording"
        self.last_refusal = None
        if move(sync=True, **kwargs) is False:
            raise RemoteMotionRefused(self.last_refusal or "motion refused")

        axes = self._axes_for(group)
        reached = {"spherical": lambda: self.get_spherical_pos(),
                   "cartesian": lambda: self.get_cartesian_pos(return_dict=True),
                   "joint": lambda: self.get_joint_pos(return_dict=True)}[group]()
        missed = self._missed_axes(axes, path[-1], reached)
        if missed:
            msg = ("Recording NOT stored: the motion ended before its target ("
                   + ", ".join(missed) + "). Repeat it and drive it to the end.")
            self.emit("motion", msg)
            raise RobotError(msg)

        recorded = self.remote_allowed_recorded()
        entry = recorded.setdefault(group, empty_recording())
        entry.setdefault("frame", []).append(list(self.frame_trsf))
        entry.setdefault("tool", []).append(list(self.tool_trsf))
        # Name lists are padded so that index i always describes pos[i], even
        # in a store that started out without names.
        for key, value in (("frame_name", self.frame()),
                           ("tool_name", self.tool())):
            names = entry.setdefault(key, [])
            names.extend([None] * (len(entry["pos"]) - len(names)))
            names.append(value)
        entry.setdefault("pos", []).append(dense.tolist())
        self.remote_allowed_recorded(recorded)
        self.on_recording_finished()
        return True

    @staticmethod
    def _missed_axes(axes, target, reached):
        """Axes on which `reached` is off `target`, formatted for a message."""
        missed = []
        for axis, want in zip(axes, target):
            got = reached[axis]
            if axis in ANGULAR_AXES:
                off = abs(wrap_angle(got - want))
                tol = RECORDING_REACHED_TOLERANCE["angle"]
            elif axis.startswith("j"):
                off = abs(got - want)
                tol = RECORDING_REACHED_TOLERANCE["angle"]
            else:
                off = abs(got - want)
                tol = RECORDING_REACHED_TOLERANCE["length"]
            if off > tol:
                missed.append(f"{axis} {got:.2f} instead of {want:.2f}")
        return missed

    @staticmethod
    def _densify(path, points_per_interval, round_to=2):
        """Linearly interpolate each column: N samples -> (N-1)*ppi + 1."""
        path = np.asarray(path, dtype=float)
        n = path.shape[0]
        if n < 2:
            return np.round(path, round_to)
        fractions = np.linspace(0, n - 1, (n - 1) * points_per_interval + 1)
        lower = np.floor(fractions).astype(int).clip(0, n - 2)
        weight = (fractions - lower)[:, None]
        return np.round(path[lower] * (1 - weight) + path[lower + 1] * weight,
                        round_to)

    def on_recording_finished(self):
        self.emit("motion", "Finished, recording")

    def set_remote_mode(self):
        self.set_profile("remote")

    def set_local(self):
        self.set_profile("default")

    # -------------------------------------------------------------- Z-Fix

    def zfix_move(self, z_lin, sync=True, timeout=None):
        """Move the linear axis while the tool keeps its pose in the lab.

        Runs the VAL3 task ``ZFix``: the arm follows the measured rail
        position and ends exactly at the start pose (see
        ``ROBOT_IMPLEMENTATION.md`` §2.7). The frames below f_linearAxis are
        fixed in the lab, so the cartesian and spherical readbacks stay put
        while the arm contracts or relaxes. With ``sync`` this waits for the
        task and raises :class:`RobotError` unless it returns 1 (done).
        Arm motions are refused while it runs; :meth:`zfix_stop` stops it.
        """
        return self._zfix_start("zfix_move", float(z_lin), sync=sync,
                                timeout=timeout)

    def zfix_sync(self, sync=True, timeout=None):
        """After an abort, move the tool back to its Z-Fix start pose."""
        return self._zfix_start("zfix_sync", sync=sync, timeout=timeout)

    def zfix_stop(self):
        """Soft stop: the rail decelerates, the arm follows it to rest and
        the tool ends at its start pose (``tcp_ret`` -2). A second stop
        during the soft stop stops rail and arm at once (-12)."""
        self.link.execute("zfix_stop", timeout=2.0)

    def zfix_running(self) -> bool:
        return self.current_task == ZFIX_TASK

    def assert_no_zfix(self):
        """Arm motions would mix into the follower's queue, and any
        ``resetMotion()`` aborts it while the rail keeps moving."""
        if self.zfix_running():
            raise RobotError("Z-Fix is running; wait for it or stop it "
                             "(zfix_stop / rob.stop()) first")

    def _zfix_start(self, cmd, *args, sync=True, timeout=None):
        if self.current_task is not None:
            raise RobotError(f"ongoing task: {self.current_task}")
        # comTcp refuses a bad target, no power, a speed mismatch and a
        # running ZFix with an error reply; all else is reported in tcp_ret.
        self.link.execute(cmd, *args, timeout=2.0)
        self.current_task, self.current_task_ret = ZFIX_TASK, None
        self.current_task_timestamp = time.time()
        self.last_remote_motion = "linear_axis"
        self.set_state(RobotState.BUSY)
        if sync:
            return self.wait_zfix(timeout)
        return None

    def wait_zfix(self, timeout=None):
        """Wait for the ZFix task; raise unless it returned 1."""
        ret = self.wait_task_finished(timeout=timeout)
        if ret != 1:
            raise RobotError(zfix_message(ret))
        return ret

    def check_task(self):
        """Also adopt a running ZFix, e.g. after a server restart. It is not
        a high-level task: stop_task() must not kill it (the rail would go
        on without the arm)."""
        task = super().check_task()
        if task is None and self.get_task_status(ZFIX_TASK)[0] >= 0:
            self.current_task, self.current_task_ret = ZFIX_TASK, None
            logger.info("adopted running task: %s", ZFIX_TASK)
        return self.current_task

    def stop_task(self):
        if self.zfix_running():
            self.zfix_stop()
            return
        super().stop_task()

    def on_event(self, event):
        super().on_event(event)
        name, _, arg = event.partition(" ")
        if name not in ("zfix_done", "zfix_stopped", "zfix_abort"):
            return
        try:
            ret = 1 if name == "zfix_done" else int(arg)
        except ValueError:
            ret = None
        if self.zfix_running():
            # Faster than the environment poll, which remains the fallback
            # (the early refusals end the task without an event).
            self._finish_task(ZFIX_TASK, ret)
        else:
            # Started from the pendant's Z-Fix page.
            self.emit("motion", zfix_message(ret))

    def on_task_finished(self, task, ret):
        super().on_task_finished(task, ret)
        if task != ZFIX_TASK:
            return
        msg = zfix_message(ret)
        if ret == 1:
            logger.info(msg)
        else:
            logger.warning(msg)
        self.emit("motion", msg)

    # -------------------------------------------------------------- motors

    def set_motors_enabled(self, value, pseudos=("cartesian", "spherical",
                                                 "linear")):
        """Create or drop the pseudo-motors of the named coordinate systems.

        Re-enabling an already-enabled group is not a no-op: it re-reads the
        destination and re-seeds every setpoint, which is what makes it safe
        to call after changing the frame or tool.
        """
        if isinstance(pseudos, str):
            pseudos = [pseudos]
        value = bool(value)
        aliases = {"linear": "linear_axis"}
        for name in pseudos:
            group = aliases.get(name, name)
            self._set_group_enabled(group, value)
        return {g: self.motors_enabled[g] for g in self.motor_groups}

    _GROUP_SPEC = {
        "cartesian": (CARTESIAN_AXES, CartesianMotor, "cartesian_destination"),
        "spherical": (SPHERICAL_AXES, SphericalMotor, "spherical_destination"),
        "joint": (JOINT_AXES, JointMotor, "joint_destination"),
        "linear_axis": (LINEAR_AXES, LinearAxisMotor, "linear_axis_destination"),
    }

    @staticmethod
    def _make_motor(cls, robot, axis):
        if cls is LinearAxisMotor:
            return cls(robot, axis, keep_tool=axis in ZFIX_AXES)
        return cls(robot, axis)

    def _read_destination(self, group):
        return {
            "cartesian": lambda: self.get_cartesian_pos(return_dict=True),
            "spherical": lambda: self.get_spherical_pos(),
            "joint": lambda: self.get_joint_pos(return_dict=True),
            "linear_axis": lambda: self.get_linear_axis_pos(return_dict=True),
        }[group]()

    def _set_group_enabled(self, group, value):
        axes, cls, destination_attr = self._GROUP_SPEC[group]
        if value == self.motors_enabled.get(group):
            if value:
                # Same-state re-enable: refresh destination and setpoints.
                destination = self._read_destination(group)
                setattr(self, destination_attr, destination)
                for motor in self.motor_groups[group].values():
                    motor.initialize()
            return
        self.motors_enabled[group] = value
        if value:
            self.motor_groups[group] = {a: self._make_motor(cls, self, a)
                                        for a in axes}
            destination = self._read_destination(group)
            setattr(self, destination_attr, destination)
            if group in ("cartesian", "spherical", "linear_axis"):
                setattr(self, f"{group}_pos", dict(destination))
            for motor in self.motor_groups[group].values():
                motor.initialize()
        else:
            self.motor_groups[group] = {}
            # The original set this to [] for the linear axis while treating it
            # as a dict everywhere else.
            setattr(self, destination_attr, None)

    def set_joint_motors_enabled(self, value):
        return self._set_group_enabled("joint", bool(value))

    @property
    def motors(self):
        """Every enabled motor, flat, keyed by axis name."""
        flat = {}
        for motors in self.motor_groups.values():
            flat.update(motors)
        return flat

    # ------------------------------------------------------------- status

    def environment_status(self):
        status = super().environment_status()
        status.update({
            "override_remote_safety": self.override_remote_safety,
            "frame": self.get_frame_tree(self.frame()),
            "tool": self.get_frame_tree(self.tool()),
            "cartesian_motors_enabled": self.motors_enabled.get("cartesian", False),
            "spherical_motors_enabled": self.motors_enabled.get("spherical", False),
            "joint_motors_enabled": self.motors_enabled.get("joint", False),
            "linear_axis_motors_enabled": self.motors_enabled.get("linear_axis",
                                                                  False),
        })
        return status

    #: Settable fields, and the command a client issues to change them. Clients
    #: build the call as ``cmd(<value>, <def_kwargs>)`` -- see the eco-side
    #: ``StaeubliTx200._set_config``. Keep the rendering stable.
    ON_POLL_CONFIG_METHODS = {
        "powered": {"cmd": "robot.set_powered", "def_kwargs": ""},
        "override_remote_safety": {"cmd": "robot.set_override_remote_safety",
                                   "def_kwargs": ""},
        "speed": {"cmd": "robot.set_monitor_speed", "def_kwargs": ""},
        "frame": {"cmd": "robot.set_frame", "def_kwargs": "change_default=True"},
        "frame_coordinates": {"cmd": "robot.set_frame_coordinates",
                              "def_kwargs": ""},
        "tool": {"cmd": "robot.set_tool", "def_kwargs": ""},
        "tool_coordinates": {"cmd": "robot.set_tool_coordinates",
                             "def_kwargs": ""},
        "cartesian_motors_enabled": {"cmd": "robot.set_motors_enabled",
                                     "def_kwargs": "pseudos=['cartesian']"},
        "spherical_motors_enabled": {"cmd": "robot.set_motors_enabled",
                                     "def_kwargs": "pseudos=['spherical']"},
    }

    def on_poll_info(self):
        """Tell clients which broadcast fields are read-only and which settable."""
        config = self.ON_POLL_CONFIG_METHODS
        info = [k for k in self.on_poll_status
                if k not in list(config) + ["pos"]]
        return {"info": info, "config": config}

    # -------------------------------------------------------------- startup

    def setup(self):
        """Bring the arm to a usable state. Safe to re-run after a reconnect."""
        self.set_state(RobotState.INITIALIZING)
        self.default_desc = DESC_DEFAULT
        self.default_speed = DEFAULT_SPEED
        self.check_tree()
        self.emit("tree", self.get_tree())
        # The persisted selection is applied even if the tree disagrees with
        # it -- refusing here would leave the server in Fault over a file edit.
        for kind, value in (("frames", self._frame_persistent()),
                            ("tools", self._tool_persistent())):
            if tree.bare(value) not in tree.names(self.tree, kind):
                logger.warning("persisted %s %s is not in the tree",
                               kind[:-1], value)
        self.set_frame(self._frame_persistent(), validate=False)
        self.set_frame(self.frame(), name="tcp_f_spherical", change_default=False)
        self.set_tool(self._tool_persistent(), validate=False)
        self.update()
        self.set_motors_enabled(True, ["cartesian", "spherical", "linear"])
        self.set_joint_motors_enabled(True)
        logger.info("%s setup complete: frame=%s tool=%s", self.name,
                    self.frame(), self.tool())

    def set_default_desc(self, desc):
        self.default_desc = desc

    def get_default_desc(self):
        return self.default_desc
