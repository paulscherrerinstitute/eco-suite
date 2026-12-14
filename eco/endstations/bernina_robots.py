from importlib import import_module
from eco.pshell.client import PShellClient
from eco.elements.assembly import Assembly
from eco.elements.adjustable import AdjustableFS, AdjustableGetSet, value_property
from eco.devices_general.motors import PshellMotor
from eco.elements.detector import DetectorGet
from eco.elements.adj_obj import AdjustableObject, DetectorObject
from eco.devices_general.utilities import Changer
import logging
import threading
from contextlib import contextmanager
from threading import Thread
import time
import numpy as np
import os
from eco.detector.jungfrau import Jungfrau
from eco.robots import tree
from eco.utilities import user_input
#: Visual robot/GPS models (Swift). Imported only when a visualization is
#: actually requested (StaeubliTx200._get_urdf), never at import or init.
BERNINA_URDF_PATH = "/sf/bernina/config/src/python/bernina_urdf/"

import requests
from requests import HTTPError


logger = logging.getLogger(__name__)


class RobotError(Exception):
    pass


#: What rob.plot_corridors()/explain_remote_move() fetch from the server.
CORRIDOR_STATE_STATEMENT = (
    "{'recorded': robot.remote_allowed_recorded(),"
    " 'deltas': robot.remote_allowed_deltas(),"
    " 'spherical': robot.get_spherical_pos(),"
    " 'cartesian': robot.get_cartesian_pos(return_dict=True),"
    " 'joint': robot.get_joint_pos(return_dict=True),"
    " 'frame': robot.frame(), 'tool': robot.tool(),"
    " 'frame_trsf': robot.frame_trsf, 'tool_trsf': robot.tool_trsf}"
)


def _plain_value(name, value):
    """A value as the robot server can evaluate it: plain Python, finite.

    Statements are sent as text and evaluated on the server, with the
    arguments written out by repr(). numpy 2 writes a numpy scalar as
    ``np.float64(20.0)``, which the server cannot evaluate, so a move with a
    value taken from numpy (a scan position, ``np.linspace``, a readback
    calculation) failed. numpy scalars and one-element arrays become Python
    numbers; NaN or infinity is refused here rather than sent as a target.
    """
    if isinstance(value, np.ndarray):
        if value.size != 1:
            raise RobotError(f"{name}: expected one number, got an array of "
                             f"shape {value.shape}")
        value = value.reshape(()).item()
    elif isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not np.isfinite(value):
            raise RobotError(f"{name}: {value} is not a valid target")
        return value
    try:
        value = float(value)    # e.g. a Decimal or another numeric type
    except (TypeError, ValueError):
        raise RobotError(f"{name}: {value!r} is not a number") from None
    if not np.isfinite(value):
        raise RobotError(f"{name}: {value} is not a valid target")
    return value


def _kwargs_literal(kwargs):
    """``a=1.0, b=2.0`` for a server statement, with every value plain."""
    return ", ".join(f"{k}={_plain_value(k, v)!r}" for k, v in kwargs.items())


_URDF_FILES = {
    "Tx200_Ceiling": "tx200_ceiling.urdf",
    "Tx200_Ceiling_16M": "tx200_ceiling_16M.urdf",
    "Tx200_Floor": "tx200_floor.urdf",
    "GPS": "gps_phi_stage_hex.urdf",
}


def _build_urdf_robot(model, jf_id=""):
    """A bernina_urdf visual model (``Tx200_Ceiling``, ``GPS``, ``Tx200_Floor``)
    for any roboticstoolbox version.

    Up to roboticstoolbox 1.4 the package's own classes are used. 1.5 moved
    ``Robot.URDF_read`` to ``roboticstoolbox.models.URDF.URDFRobot`` (three
    return values instead of four) and ``Robot()`` no longer accepts
    ``urdf_string``/``urdf_filepath``, so bernina_urdf's classes fail with
    "'Tx200_Ceiling' object has no attribute 'URDF_read'". The same model is
    then built here from the package's URDF files and helpers.
    """
    if BERNINA_URDF_PATH not in os.sys.path:
        os.sys.path.insert(0, BERNINA_URDF_PATH)
    from roboticstoolbox import Robot
    import bernina_urdf.models as models

    if hasattr(Robot, "URDF_read"):
        if model == "Tx200_Ceiling":
            return models.Tx200_Ceiling(jf_id=jf_id or "")
        return getattr(models, model)()

    from roboticstoolbox.models.URDF.URDFRobot import URDF_read
    from bernina_urdf.utilities import Motion_Visualization, conversions

    key = "Tx200_Ceiling_16M" if model == "Tx200_Ceiling" and "07" in (jf_id or "") else model
    links, name, _ = URDF_read(models.basepath.joinpath(_URDF_FILES[key]))
    cls = conversions(type(model, (Robot,), {}))
    robot = cls(links, name=name, manufacturer="Huber" if model == "GPS" else "Staeubli")
    if model == "Tx200_Floor":
        robot.sim = Motion_Visualization(robot=robot)
    else:
        robot.sim = Motion_Visualization(
            robot=robot,
            camera_views=[[[-3.000, 0, 1.500], [0, 0, 1.500]]],
            links=robot.links,
        )
    return robot


def _navigate_tree(tr, kind, active, missing, choices):
    """Full tree in the terminal; arrow keys move, Enter selects, q/Esc cancels."""
    from simple_term_menu import TerminalMenu

    names = tree.names(tr, kind)
    # The menu draws its own cursor, so the tree goes in without one.
    lines = [line[1:] for line in tree.render(tr, kind, active=active, missing=missing)]
    menu = TerminalMenu(
        lines,
        cursor_index=names.index(active) if active in names else 0,
        title=f"Select {kind[:-1]} (● active)   ↑/↓ navigate   enter: select   q/esc: quit",
    )
    picked = menu.show()
    if picked is None:
        return None
    if names[picked] not in choices:
        raise RobotError(f"{names[picked]} is not defined on the controller")
    return names[picked]


def _choose_numbered(tr, kind, active, missing, choices):
    """Fallback without a terminal: numbered tree, answer through user_input.ask."""
    lines = tree.render(tr, kind, active=active, missing=missing)
    numbered = []
    for line, (_, name, _, _) in zip(lines, tree.flatten(tr, kind)):
        tag = f"{choices.index(name):3d}" if name in choices else "   "
        numbered.append(f"{tag} {line}")
    print(f"Select {kind[:-1]} (● active):\n" + "\n".join(numbered))
    answer = user_input.ask("Number (empty to cancel): ").strip()
    if not answer:
        return None
    try:
        return choices[int(answer)]
    except (ValueError, IndexError):
        raise RobotError(f"Invalid choice: {answer}")


class RobotMotors(Assembly):
    def __init__(self, name=None, robot=None, motors=[]):
        super().__init__(name=name)
        for [name, name_pshell, unit, *limits_name] in motors:
            self._append(
                PshellMotor,
                robot=robot,
                name=name,
                name_pshell=name_pshell,
                unit=unit,
                limits_name=limits_name[0] if limits_name else None,
                is_setting=True,
                is_display=True,
            )


class StaeubliTx200(Assembly):
    def __init__(
        self,
        name=None,
        pshell_url=None,
        robot_config=None,
        pgroup_adj=None,
        jf_config=None,
        recspace_conv="escape.swissfel.recspace_conv:THC_robot",
    ):
        """Robot arm at SwissFEL Bernina.\
        """
        super().__init__(name=name)
        self._tree = None
        self.pc = PShellClient(pshell_url)
        self.pc.start_sse_event_loop_task(None, self._on_event)
        self.rc = robot_config
        self._cb = False
        self._cache = {}
        self._info_fields = {}
        self._info_fields_server = {"server_status": "None"}
        self._config_fields = {}
        self._do_update()
        self._get_on_poll_info()
        self._append(
            DetectorGet,
            self._get_info,
            cache_get_seconds=None,
            name="_info",
            is_setting=False,
            is_display=False,
        )
        self._append(
            DetectorObject,
            self._info,
            name="info",
            is_display="recursive",
            is_setting=False,
        )
        self._append(
            AdjustableGetSet,
            self._get_config,
            self._set_config,
            set_returns_changer=True,
            cache_get_seconds=None,
            precision=0,
            check_interval=False,
            name="_config",
            is_setting=False,
            is_display=False,
        )
        self._append(
            AdjustableObject,
            self._config,
            name="config",
            is_setting=True,
            is_display="recursive",
        )

        # appending pshell motors
        motors_cart = [
            ["z_lin", "z_lin", "mm"],
            # Z-Fix: the same rail, the arm keeps the tool in place in the lab
            ["z_lin_fix", "z_lin_fix", "mm", "z_lin"],
            ["x", "x", "mm"],
            ["y", "y", "mm"],
            ["z", "z", "mm"],
            ["rx", "rx", "deg"],
            ["ry", "ry", "deg"],
            ["rz", "rz", "deg"],
        ]
        motors_sph = [
            ["gamma", "gamma", "deg"],
            ["delta", "delta", "deg"],
            ["t_det", "r", "mm"],
            # Detector rotation about the tool's own x/y/z axes, about the
            # tool point, on top of the pointing orientation (0 = pointing
            # away from the sample as before). A server older than these
            # axes reports no value and refuses the move with a clear error
            # (PshellMotor._server_has_axis). Soft limits start at 0/0, i.e.
            # nothing moves until limits are set.
            ["rx_det", "rx_det", "deg"],
            ["ry_det", "ry_det", "deg"],
            ["rz_det", "rz_det", "deg"],
        ]
        motors_joint = [
            ["j1", "j1", "deg"],
            ["j2", "j2", "deg"],
            ["j3", "j3", "deg"],
            ["j4", "j4", "deg"],
            ["j5", "j5", "deg"],
            ["j6", "j6", "deg"],
        ]
        self._append(
            RobotMotors,
            name="joint",
            robot=self,
            motors=motors_joint,
            is_display="recursive",
            is_setting=True,
        )
        self._append(
            RobotMotors,
            name="cartesian",
            robot=self,
            motors=motors_cart,
            is_display="recursive",
            is_setting=True,
        )
        self._append(
            RobotMotors,
            name="spherical",
            robot=self,
            motors=motors_sph,
            is_display="recursive",
            is_setting=True,
        )
        # The visual model (bernina_urdf + roboticstoolbox + Swift) is built on
        # first use by show()/simulate(), see _get_urdf: a broken or slow
        # visualization stack must never affect loading the robot itself.
        self._urdf = None
        self._urdf_error = None
        self._append(
            AdjustableFS,
            f"/sf/bernina/code/gac-bernina/eco_cnf_bernina/reference_values/robot_auto_update_simulation.json",
            default_value=True,
            name="auto_update_simulation",
            is_setting=False,
            is_display=False,
        )
        ### adding JF ###
        if robot_config is not None:
            if robot_config.jf_id():
                try:
                    self._append(
                        Jungfrau,
                        robot_config.jf_id(),
                        pgroup_adj=pgroup_adj,
                        config_adj=jf_config,
                        name=robot_config.jf_name(),
                    )
                    # which Jungfrau that is, in the robot's own display: the id
                    # comes from config_bernina.robot_config.jf_id, and a stale
                    # one (a detector no longer mounted) is otherwise invisible
                    # until its streams fail
                    jf_id = robot_config.jf_id()
                    self._append(
                        DetectorGet,
                        lambda: jf_id,
                        name=f"{robot_config.jf_name()}_jf_id",
                        is_status=True,
                        is_display=True,
                    )
                    if "JF01" in robot_config.jf_id():
                        tool = "t_JF01T03"
                        self.det_diff.shape = np.array([1030, 1614])
                    elif "JF07" in robot_config.jf_id():
                        self.det_diff.shape = np.array([4432, 4215])
                except Exception as e:
                    print("Adding of JF detector failed with:")
                    print(e)

        if robot_config is not None:
            try:
                if robot_config.diffcalc():
                    from ..utilities.recspace import Crystals

                    self.configuration = ["robot", robot_config.goniometer()]
                    self._append(
                        Crystals,
                        diffractometer_you=self,
                        name="diffcalc",
                        is_setting=False,
                        is_display=False,
                    )
            except Exception as e:
                print("Adding diffractometer for diffcalc calculation failed with:")
                print(e)
            try:
                if robot_config.diffcalc():
                    from .bernina_diffractometers import append_recspace

                    self.configuration = ["robot", robot_config.goniometer()]
                    append_recspace(self, self.configuration + ["diffcalc"])
            except Exception as e:
                print("Adding recspace failed with:")
                print(e)
        if recspace_conv is not None:
            module_name, Conv_name = recspace_conv.split(":")
            Conv = getattr(import_module(module_name), Conv_name)
            self.recspace_conv = Conv()
        else:
            self.recspace_conv = None

    def _get_info(self):
        d = {k: v for k, v in self._cache.items() if k in self._info_fields}
        d.update(self._info_fields_server)
        return d

    # ------------------------------------------ predicted arm configuration
    #: Before a spherical or cartesian move (rob.move and the single axes),
    #: ask the controller for the planned joint path and check it
    #: (eco.robots.arm_model.analyze_joint_path): "ask" (default) asks only
    #: when something is flagged, "warn" only prints, False skips the check
    #: (it costs one simulation on the controller, a fraction of a second).
    motion_preview = "ask"

    _PREVIEW_STATEMENTS = {
        "spherical": "robot.move_spherical({args}, simulate=True, coordinates='joint')",
        "cartesian": "robot.move_cartesian({args}, simulate=True, coordinates='joint')",
        "joint": "robot.move_joint({args}, simulate=True)",
    }
    _PREVIEW_AXES = {
        "spherical": ("r", "t_det", "gamma", "delta", "rx_det", "ry_det", "rz_det"),
        "cartesian": ("x", "y", "z", "rx", "ry", "rz"),
        "joint": ("j1", "j2", "j3", "j4", "j5", "j6"),
    }

    def planned_joint_path(self, **target):
        """The joint path (N x 6, deg) the controller plans for a move with
        these keywords (as for rob.move), without moving. None if the
        controller refuses it (unreachable)."""
        target = self._server_axes(target)
        kind = next((k for k, axes in self._PREVIEW_AXES.items()
                     if any(a in target for a in axes)), None)
        if kind is None:
            raise RobotError(f"No known coordinate among {sorted(target)}")
        args = ", ".join(f"{k}={float(_plain_value(k, v))!r}" for k, v in target.items())
        path = self.get_eval_result(self._PREVIEW_STATEMENTS[kind].format(args=args),
                                    timeout=30)
        if path is False or path is None:
            return None
        return np.asarray(path, dtype=float)

    def preview_motion(self, print_result=True, **target):
        """Predict what the arm's joints do in a move (keywords as for
        rob.move), from the controller's own planned path: the wrist passing
        through or near its singularity (j5 = 0, where j4/j6 can turn by up
        to 180 deg), joints swinging far, the arm stretching out (j3 = 0),
        joint limits. Nothing moves. Returns the analysis (see
        eco.robots.arm_model.analyze_joint_path)."""
        from eco.robots import arm_model

        path = self.planned_joint_path(**target)
        if path is None:
            result = {"warnings": ["the controller cannot plan this move "
                                   "(target not reachable)"], "joints": {},
                      "min_abs_j5": None, "wrist_flip": False}
        else:
            result = arm_model.analyze_joint_path(path)
        if print_result:
            print(arm_model.describe_path(result))
        return result

    def _preview_before_move(self, target, preview=None):
        """Called before a move. Asks or warns when the planned path is
        flagged; a "no" cancels the move."""
        mode = self.motion_preview if preview is None else preview
        if mode not in ("ask", "warn", True, False):
            raise RobotError(f"preview must be 'ask', 'warn' or False, not {mode!r}")
        if mode is False:
            return
        target = self._server_axes(target)
        if not any(a in target for a in self._PREVIEW_AXES["spherical"]
                   + self._PREVIEW_AXES["cartesian"]):
            return             # joint moves interpolate in joint space
        try:
            result = self.preview_motion(print_result=False, **target)
        except RobotError as exc:
            print(f"Motion preview not available ({exc}); moving without it.")
            return
        if not result["warnings"]:
            return
        from eco.robots import arm_model
        print(arm_model.describe_path(result))
        if mode in ("ask", True):
            answer = input("Move anyway? [y/n] ")
            if str(answer).strip().lower() not in ("y", "yes"):
                raise RobotError("Motion cancelled after the preview.")

    def _preview_axis_move(self, axis, value):
        """Hook for the single-axis motors (rob.spherical.gamma.mv ...)."""
        if axis in self._PREVIEW_AXES["spherical"] + self._PREVIEW_AXES["cartesian"]:
            self._preview_before_move({axis: value})

    def arm_model(self, refresh=False, spread=(10.0, 8.0)):
        """An offline TX200 model (eco.robots.arm_model.ArmModel) calibrated
        against the controller for the current frame and tool: the current
        pose plus paths the controller plans (not moves) to a few spherical
        targets +-`spread` (gamma, delta) around it. Cached per frame/tool.
        Returns (model, info) with info["residual"]: how closely the model
        reproduces the controller there (mm, deg)."""
        from eco.robots import arm_model as am

        state = self.get_eval_result(
            "{'joint': robot.get_joint_pos(return_dict=True),"
            " 'cartesian': robot.get_cartesian_pos(return_dict=True),"
            " 'spherical': robot.get_spherical_pos(),"
            " 'frame': robot.frame(), 'tool': robot.tool(),"
            " 'tool_trsf': robot.tool_trsf}", timeout=20)
        key = (state["frame"], state["tool"])
        cache = self.__dict__.setdefault("_arm_models", {})
        if key in cache and not refresh:
            return cache[key]
        jkeys, ckeys = am.JOINTS, ["x", "y", "z", "rx", "ry", "rz"]
        pairs = [([state["joint"][k] for k in jkeys],
                  [state["cartesian"][k] for k in ckeys])]
        sph = state["spherical"]
        dg, dd = spread
        for g, d in ((dg, 0), (-dg, 0), (0, dd), (0, -dd), (dg, dd), (-dg, -dd)):
            args = f"gamma={sph['gamma'] + g!r}, delta={sph['delta'] + d!r}"
            joints = self.get_eval_result(
                f"robot.move_spherical({args}, simulate=True, coordinates='joint')",
                timeout=30)
            carts = self.get_eval_result(
                f"robot.move_spherical({args}, simulate=True, coordinates='cartesian')",
                timeout=30)
            if not joints or not carts or len(joints) != len(carts):
                continue
            pairs += list(zip(joints, carts))
        model, residual = am.calibrate(pairs, state["tool_trsf"])
        info = {"residual": residual, "frame": key[0], "tool": key[1],
                "tool_trsf": state["tool_trsf"]}
        cache[key] = (model, info)
        return model, info

    def plot_wrist_map(self, gamma_span=20.0, delta_span=15.0, step=1.0,
                       t_det=None, rx_det=None, ry_det=None, rz_det=None,
                       corridors=True, refresh_model=False):
        """Map of the wrist singularity around the current position: |j5|
        over gamma +-`gamma_span` and delta +-`delta_span` (deg) at the
        current t_det and detector rotation (or the ones given), from an
        offline model calibrated against the controller (rob.arm_model). A
        move whose path crosses the black line (j5 = 0) flips the wrist;
        the hatched band is |j5| < 5 deg. The recorded corridors are drawn
        on top. Takes a few seconds."""
        import matplotlib.pyplot as plt
        from eco.robots import arm_model as am

        model, info = self.arm_model(refresh=refresh_model)
        state = self._corridor_state()
        sph = state["spherical"]
        r = sph["r"] if t_det is None else float(t_det)
        det = {k: (sph.get(k) or 0.0) if v is None else float(v)
               for k, v in (("rx_det", rx_det), ("ry_det", ry_det),
                            ("rz_det", rz_det))}
        gammas = np.arange(sph["gamma"] - gamma_span, sph["gamma"] + gamma_span + step / 2, step)
        deltas = np.arange(sph["delta"] - delta_span, sph["delta"] + delta_span + step / 2, step)
        seed = [state["joint"][k] for k in am.JOINTS]
        j5, _ = am.wrist_map(model, info["tool_trsf"], seed, gammas, deltas, r,
                             start=(sph["gamma"], sph["delta"]), **det)
        res = info["residual"]
        fig, ax = plt.subplots(figsize=(10, 6.5))
        am.plot_wrist_map(
            gammas, deltas, j5, current=(sph["gamma"], sph["delta"]),
            recorded=state["recorded"] if corridors else None, ax=ax,
            title=(f"Wrist singularity at t_det {r:.0f} mm, "
                   + ", ".join(f"{k} {v:.1f}" for k, v in det.items())
                   + f"\n{info['frame']} / {info['tool']}; model vs controller: "
                   f"{res['position_mm']:.1f} mm, {res['angle_deg']:.2f}° "
                   f"({res['pairs']} poses)"))
        try:
            plt.show(block=False)
        except Exception:
            pass
        return fig

    def tool_calibration(self, live, frames=20, window=12):
        """Refine the detector tool coordinates from the attenuated direct
        beam on the detector (eco.robots.tool_calibration): start at gamma =
        delta = 0 with the detector rotations at 0, then

            tc = rob.tool_calibration(jf.live)
            tc.measure_zero()                      # S0: jfview's center
            tc.gamma_delta_steps(step=1.0)         # pixel axes, distance D
            tc.rz_scan([-30, -15, 0, 15, 30], gamma=1.5)   # tool axis pixel C
            tc.tilt_scan("rx_det", [-8, -4, 0, 4, 8])      # or "ry_det": tool z
            tc.result(reference=(col, row))        # proposed tool coordinates

        Each step moves with rob.move and returns to its start. Nothing is
        applied; set the result with rob.config.tool_coordinates(...)."""
        from eco.robots.tool_calibration import ToolCalibration

        return ToolCalibration(self, live, frames=frames, window=window)

    # --------------------------------------------- remote-motion corridors
    def _corridor_state(self):
        """Recordings, tolerances and the current pose, in one server call."""
        return self.get_eval_result(CORRIDOR_STATE_STATEMENT, timeout=20)

    @staticmethod
    def _server_axes(kwargs):
        kwargs = dict(kwargs)
        if "t_det" in kwargs:
            kwargs["r"] = kwargs.pop("t_det")
        return kwargs

    def explain_remote_move(self, print_result=True, **target):
        """Would this move be allowed in remote mode, and if not, why?

        Same keywords as rob.move(); axes not given keep their current value.
        Checks against the recorded corridors and tolerances from the server
        with the current frame and tool, from the current position, without
        moving anything (eco.robots.corridors.explain). Returns its result;
        prints a short explanation, e.g. "corridor #0: start ok; target:
        gamma off by 1.00 deg (tolerance 1 deg)".
        """
        from eco.robots import corridors as cor

        target = self._server_axes(target)
        kind = next((k for k, axes in cor.AXES.items()
                     if any(a in target for a in axes)), None)
        if kind is None:
            raise RobotError(f"No known coordinate among {sorted(target)}")
        state = self._corridor_state()
        start = {k: v for k, v in state[kind].items() if v is not None}
        goal = dict(start, **{k: float(_plain_value(k, v)) for k, v in target.items()})
        result = cor.explain(
            state["recorded"], state["deltas"], start, goal, kind,
            frame_trsf=state["frame_trsf"], tool_trsf=state["tool_trsf"],
            frame_name=state["frame"], tool_name=state["tool"])
        if print_result:
            print(cor.describe(result))
        return result

    def plot_corridors(self, kind="spherical", fig=None, **target):
        """Plot the recorded remote-motion corridors of one coordinate system
        ("spherical", "cartesian" or "joint"), with the current position and,
        if target keywords are given (as for rob.move), the target.

        spherical: 3-D view of the tool-point paths with the allowed band, a
        sky map from the sample, a zoomed gamma/delta map and a table of
        t_det and the detector rotations per corridor. Corridors recorded
        with another frame or tool are dashed.
        """
        import matplotlib.pyplot as plt
        from eco.robots import corridors as cor

        state = self._corridor_state()
        current = {k: v for k, v in state[kind].items() if v is not None}
        goal = (dict(current, **{k: float(_plain_value(k, v)) for k, v in
                                 self._server_axes(target).items()})
                if target else None)
        if fig is None:
            fig = plt.figure(figsize=(15, 9) if kind == "spherical" else (10, 7))
        cor.plot_corridors(state["recorded"], state["deltas"], kind,
                           current=current, target=goal,
                           frame_name=state["frame"], tool_name=state["tool"],
                           fig=fig)
        try:
            fig.canvas.draw_idle()
            plt.show(block=False)
        except Exception:
            pass
        return fig

    def set_override_remote_safety(self, value, password=None):
        """Switch the remote safety override on (True) or off (False).

        On, every remote motion is allowed regardless of the recorded
        corridors. Switching it on needs the override password, asked for
        here (not echoed, not stored, not in the session history); off needs
        none. Against a server older than the password (1.1.0) this falls
        back to the plain call, as before.
        """
        value = bool(value)
        if value and password is None:
            import getpass
            password = getpass.getpass("Robot override password: ")
        response = requests.post(
            self.pc.url + "api/override_remote_safety",
            json={"value": value, **({"password": password} if value else {})},
            timeout=30,
        )
        if response.status_code == 404:
            # Older server without the endpoint: no password there.
            self._set_eval_cmd(f"robot.set_override_remote_safety({value})",
                               stopper=self.stop)
            return value
        try:
            result = response.json()
        except ValueError:
            response.raise_for_status()
            raise
        if response.status_code != 200:
            raise RobotError(result.get("exception", response.text))
        state = result["override_remote_safety"]
        print("Remote safety override is "
              + ("ON: every remote motion is allowed." if state else
                 "off: remote motions need a recorded corridor."))
        return state

    def _set_config(self, fields):
        changed_item = [[k, v] for k, v in fields.items() if v != self._cache[k]]
        if len(changed_item) > 1:
            raise RobotError("Changing multiple fields at once")
        elif len(changed_item) == 0:
            return
        k, v = changed_item[0]
        if k == "override_remote_safety":
            if v:
                # Needs the password, asked for in the calling thread --
                # this runs in a Changer thread.
                raise RobotError(
                    "Switching the override on needs the password: "
                    "rob.set_override_remote_safety(True)")
            self.set_override_remote_safety(False)
            return
        method = self._config_fields[k]
        if type(v) != str:
            v = str(v)
        else:
            v = "'" + v + "'"
        cmd = method["cmd"] + "(" + v + "," + method["def_kwargs"] + ")"
        return self._set_eval_cmd(cmd, stopper=self.stop)

    def _get_config(self):
        return {k: v for k, v in self._cache.items() if k in self._config_fields.keys()}

    def gui(self):
        cmd = ["caqtdm", "/sf/bernina/config/src/caqtdm/robot/robot.ui"]
        return self._run_cmd(" ".join(cmd))

    def reset_motion(self):
        self.get_eval_result("robot.reset_motion()")

    def stop(self):
        """Stop all robot motion, whichever eco session started it.

        Works while the server is busy with another session's move or
        recording. The server halts the arm and the linear axis, aborts every
        running command, discards all queued motions and leaves the robot
        ready for new commands.
        """
        response = requests.post(self.pc.url + "api/stop", timeout=15)
        try:
            result = response.json()
        except ValueError:
            response.raise_for_status()
            raise
        if result.get("aborted"):
            print(f"Aborted server commands {result['aborted']}.")
        if result.get("errors"):
            raise RobotError("Stop incomplete:\n" + "\n".join(result["errors"]))
        if not result.get("ready"):
            print(f"Robot stopped, but not ready: server {result['server_state']}, "
                  f"robot {result['robot_state']}.")
        return result

    # Detector rotations not named in a spherical move keep their current
    # value. Warn when a kept one is noticeably nonzero, so a rotation left
    # over from earlier work does not go unnoticed.
    DET_ROTATION_WARN_DEG = 0.01

    def _warn_kept_det_rotations(self, given):
        """Print a warning for every rx_det/ry_det/rz_det not in `given`
        whose current value exceeds DET_ROTATION_WARN_DEG in magnitude.
        Never raises: a failing readback must not block the move."""
        kept = []
        for k in ("rx_det", "ry_det", "rz_det"):
            if k in given:
                continue
            try:
                v = self.spherical.__dict__[k].get_current_value()
            except Exception:
                continue
            if v is not None and abs(v) > self.DET_ROTATION_WARN_DEG:
                kept.append(f"{k}={v:.3f}")
        if kept:
            print("Warning: detector rotation kept at its current value: "
                  + ", ".join(kept) + " deg (pass it explicitly, e.g. rz_det=0, to change it).")
        return kept

    #: Default of ``power_for_motion`` for rob.move() and the single motors
    #: (rob.spherical.gamma.mv(...)): "ask", True or False. Only used in
    #: remote mode, and only when the robot is not powered already.
    power_for_motion = "ask"

    def _decide_motion_power(self, power_for_motion=None):
        """Before a motion, in the calling thread: must it power the robot on
        (and off afterwards)? Asks when ``power_for_motion`` is "ask".

        Nothing to do outside remote mode (the pendant powers the arm there)
        and when the robot is powered already -- then no question is asked
        and the power stays as it is. Answering no cancels the motion.
        """
        choice = self.power_for_motion if power_for_motion is None else power_for_motion
        if choice not in ("ask", True, False):
            raise RobotError(f"power_for_motion must be 'ask', True or False, not {choice!r}")
        if choice is False:
            return False
        try:
            if self.info.mode() != "remote":
                return False
        except Exception:
            return False
        if self.get_eval_result("robot.is_powered()"):
            return False
        if choice == "ask":
            answer = input("Robot is not powered. Power on for this motion "
                           "and off afterwards? [y/n] ")
            if str(answer).strip().lower() not in ("y", "yes"):
                raise RobotError("Motion cancelled: the robot is not powered.")
        return True

    @contextmanager
    def _motion_power(self, needed):
        """Power on before the block and off after it -- also when the motion
        fails or is aborted -- if `needed` (from _decide_motion_power)."""
        if not needed:
            yield
            return
        print("Powering the robot for the motion.")
        self.get_eval_result("robot.set_powered(True)")
        try:
            yield
        finally:
            try:
                self.get_eval_result("robot.set_powered(False)")
                print("Robot power switched off after the motion.")
            except Exception as exc:
                print(f"WARNING: could not switch the robot power off: {exc}")

    def move(
        self, check=True, wait=True, update_value_time=0.05, timeout=240,
        power_for_motion=None, preview=None, **kwargs
    ):
        """
        This method invokes a spherical, cartesian or joint motion command depending
        on the passed keywords.

        If any of "x", "y", "z", "rx", "ry", "rz" are in the keyword arguments: cartesian motion
        If any of "r", "gamma", "delta" are in the keyword arguments: spherical motion
        If any of "j1" to "j6" are in the keyword arguments: joint motion

        preview: check the planned joint path first (wrist singularity, big
        joint swings, stretched arm, joint limits) -- see rob.motion_preview
        for the values; None uses rob.motion_preview.

        power_for_motion: in remote mode, with the robot not powered: "ask"
        (default, see rob.power_for_motion) asks before powering on, True
        powers on without asking, False leaves the power alone. Power
        switched on here is switched off again after the motion. A robot
        that is powered already is left as it is, without a question.
        """
        if self.info.server_status == "Busy":
            raise RobotError(
                "The server is busy with a recording or general motion. To stop it, type: rob.stop()"
            )
        cart_kwargs = np.any(
            [s in kwargs.keys() for s in ["x", "y", "z", "rx", "ry", "rz"]]
        )
        sph_kwargs = np.any(
            [s in kwargs.keys() for s in
             ["r", "t_det", "gamma", "delta", "rx_det", "ry_det", "rz_det"]]
        )
        joint_kwargs = np.any(
            [s in kwargs.keys() for s in ["j1", "j2", "j3", "j4", "j5", "j6"]]
        )
        if sum([cart_kwargs, sph_kwargs, joint_kwargs]) > 1:
            raise RobotError("Please only pass cartesian, spherical or joint keywords")
        if not (cart_kwargs or sph_kwargs or joint_kwargs):
            raise RobotError(f"No known coordinate among {sorted(kwargs)}")
        kwargs = {k: _plain_value(k, v) for k, v in kwargs.items()}
        coordinates = None
        for c, b in zip(
            ["cartesian", "spherical", "joint"], [cart_kwargs, sph_kwargs, joint_kwargs]
        ):
            if b:
                coordinates = c

        if not self.config.powered():
            if self.info.mode() == "remote":
                print(
                    "Robot is not powered (rob.config.powered), motion will not start."
                )
        if check:
            for k, value in kwargs.items():
                lim_low, lim_high = self.__dict__[coordinates].__dict__[k].get_limits()
                if not ((lim_low <= value) and (value <= lim_high)):
                    raise RobotError(f"{k}: Soft limits violated!")
        if coordinates == "spherical":
            self._warn_kept_det_rotations(kwargs)
        if "t_det" in kwargs.keys():
            t = kwargs.pop("t_det")
            kwargs["r"] = t

        self._preview_before_move(kwargs, preview)
        power = self._decide_motion_power(power_for_motion)
        with self._motion_power(power):
            self._set_eval_cmd(
                f"robot.general_motion({_kwargs_literal(kwargs)})",
                stopper=self.abort_record,
                timeout=1200,
                background=False,
                stopper_msg="Motion aborted by user, resetting all motions.",
            )

    ######## Utility functions ##########
    def restart_server(self):
        self.pc.eval(":restart")

    def cart2sph(self, x=None, y=None, z=None, return_dict=True, rx=None,
                 ry=None, rz=None):
        """Spherical coordinates of a pose; with rx/ry/rz given also the
        detector rotation rx_det/ry_det/rz_det (needs a server that has them).
        """
        vals = {k: v for k, v in zip(["x", "y", "z"], [x, y, z]) if not v is None}
        if None not in (rx, ry, rz):
            vals.update(rx=rx, ry=ry, rz=rz, with_det=True)
        return self.get_eval_result(cmd=f"robot.cart2sph({_kwargs_literal(vals)})")

    def sph2cart(self, gamma=None, delta=None, t_det=None, return_dict=True,
                 rx_det=None, ry_det=None, rz_det=None):
        """Cartesian pose of spherical coordinates. rx_det/ry_det/rz_det
        (detector rotation about the tool axes) need a server that has them;
        left out, the result is the plain pointing orientation."""
        vals = {
            k: v
            for k, v in zip(["gamma", "delta", "r", "rx_det", "ry_det", "rz_det"],
                            [gamma, delta, t_det, rx_det, ry_det, rz_det])
            if not v is None
        }
        return self.get_eval_result(cmd=f"robot.sph2cart({_kwargs_literal(vals)})")

    def remote_connection_to_server(self, resolution="2048x1280"):
        cmd = f"xfreerdp /v:PC14742 /size:{resolution} /u:gac-bernina@psich"
        return self._run_cmd(cmd)

    def set_central_pixel(self, px=(None, None)):
        """
        px: tuple (x,y)
        This function sets the central pixel of the detector as shown in the visualization.
        If no argument is given, the pixel is set to the center of the detector.
        """
        if px[0] is None:
            x, y = [0, 0]
        else:
            x, y = (np.asarray(px) - self.__dict__[self.rc.jf_name()].shape / 2) * 75e-3
        tool = "t_" + self.rc.jf_id().split("V")[0]
        try:
            elog = self._get_elog()
            elog.post(f"<h1>Changing central pixel of {self.rc.jf_name()} to {px}</h1>")
        except:
            print("Elog posting failed")
        try:
            self.config.tool.mv_elog(tool)
            time.sleep(1)
            return self.config.tool_coordinates.mv_elog([x, y, 0, 0, 0, 0])
        except:
            self.config.tool.mv(tool)
            time.sleep(1)
            return self.config.tool_coordinates.mv([x, y, 0, 0, 0, 0])

    def get_central_pixel(self):
        tool = "t_" + self.rc.jf_id().split("V")[0]
        if self.config.tool().split(".")[-1] == tool:
            return np.round(
                np.array(self.config.tool_coordinates())[0:2] / 75e-3
                + self.__dict__[self.rc.jf_name()].shape / 2,
                1,
            )
        else:
            raise RobotError(
                f"The current tool {self.config.tool()} is different from the expected detector tool {tool}"
            )

    ######## Frame/tool tree ##########
    def _get_tree(self):
        """The tree the server broadcasts; asked for directly if not yet received."""
        if self._tree is None:
            try:
                self._tree = self.get_eval_result("robot.get_tree()")
            except RobotError as e:
                raise RobotError(f"The robot server does not provide a frame/tool tree: {e}")
        return self._tree

    def show_tree(self, kind=None):
        """
        Print the frame and/or tool tree (kind = "frame" or "tool"), with the
        active one marked by ● and entries missing on the controller flagged.
        """
        tr = self._get_tree()
        kinds = ["frames", "tools"] if kind is None else [kind.rstrip("s") + "s"]
        for k in kinds:
            active = getattr(self.config, k[:-1])()
            print(f"{k} (source: {tr.get('source')})")
            print("\n".join(tree.render(tr, k, active=active, missing=tr["missing"][k])))

    def select_tool(self, elog=False):
        """
        Navigate the tool tree with the arrow keys and apply the selection with Enter
        (Esc or q cancels). Returns the selected tool, or None when cancelled.
        """
        return self._select("tools", elog=elog)

    def select_frame(self, elog=False):
        """
        Navigate the frame tree with the arrow keys and apply the selection with Enter
        (Esc or q cancels). Returns the selected frame, or None when cancelled.
        """
        return self._select("frames", elog=elog)

    def _select(self, kind, elog=False):
        tr = self._get_tree()
        adj = getattr(self.config, kind[:-1])
        active = tree.bare(adj())
        missing = tr["missing"][kind]
        choices = [n for n in tree.names(tr, kind) if n not in missing]
        if not choices:
            raise RobotError(f"No usable {kind} in the tree")
        if threading.current_thread() is threading.main_thread() and os.sys.stdin.isatty():
            name = _navigate_tree(tr, kind, active, missing, choices)
        else:
            name = _choose_numbered(tr, kind, active, missing, choices)
        if name is None or name == active:
            return name
        if elog:
            try:
                adj.mv_elog(name)
                return name
            except Exception as e:
                print(f"Elog posting failed ({e}), changing {kind[:-1]} without it")
        adj(name)
        return name

    ######## Motion recording ##########
    def record_motion(self, **kwargs):
        """
        This function is used to record trajectories, which are considered safe for remote commands.
        The move has to be exectuted in manual mode and no other motion is allowed until the
        move is either finished or aborted by ctrl + c. To abort the command from a different
        eco session, use rob.stop().
        """
        if "t_det" in kwargs.keys():
            t = kwargs.pop("t_det")
            kwargs["r"] = t
        self._set_eval_cmd(
            f"robot.record_motion({_kwargs_literal(kwargs)})",
            stopper=self.abort_record,
            timeout=1200,
            background=False,
            stopper_msg="Recording aborted by user, resetting all motions.",
        )

    def abort_record(self):
        """
        This functions aborts any motion, which is blocking other commands
        such as a record_motion command executed in a different session.

        Same as stop(): one server call that is neither refused while the
        server is busy nor depends on the SSE state having caught up.
        """
        return self.stop()

    def reset_recorded_motions(self, index=None, motion=None):
        """
        Resets all motions if no kwargs are given.
        If motion = "cartesian", "spherical" or "joint" and index of recorded motion is given, only this one is removed.
        """
        if not index is None:
            return self.get_eval_result(
                # motion is a name ("spherical"): it was sent unquoted, which
                # the server could not evaluate.
                cmd=f"robot.reset_recorded_motions(index={int(index)}, motion={motion!r})"
            )
        else:
            return self.get_eval_result(cmd=f"robot.reset_recorded_motions()")

    ######## Motion simulation ##########
    def simulate(self, resume_realtime="question", **kwargs):
        """
         This method involves communication with the robot controller to interpolate
         the cartesian, spherical or joint motion depending on the passed keywords.
         By default with no specific keyword arguments, the stored commands on the robot
         controller are simulated.

         If any of "x", "y", "z", "rx", "ry", "rz" are in the keyword arguments:
             simulate cratesian motion using the helper function _simulate_cartesian_motion --> see docstring for details

         Else if any of "r", "gamma", "delta" are in the keyword arguments:
             simulate spherical motion using the helper function _simulate_spherical_motion --> see docstring for details

        Else if any of "j1" to "j6" are in the keyword arguments:
            simulate joint motion using the helper function _simulate_joint_motion --> see docstring for details

         coordinates = "joint":
             the coordinates in which the interpolated values are returned.
             Options are "joint" (default) or "spherical" / "cartesian"

         plot = True:
             if plot = True, the interpolated motion will be shown in a browser window
             if plot = False, an array of the interpolated positions will be returned
        """
        if np.any([s in kwargs.keys() for s in ["x", "y", "z", "rx", "ry", "rz"]]):
            return self._simulate_cartesian_motion(
                resume_realtime=resume_realtime, **kwargs
            )
        elif np.any([s in kwargs.keys() for s in ["t_det", "gamma", "delta",
                                                  "rx_det", "ry_det", "rz_det"]]):
            return self._simulate_spherical_motion(
                resume_realtime=resume_realtime, **kwargs
            )
        elif np.any([s in kwargs.keys() for s in ["j1", "j2", "j3", "j4", "j5", "j6"]]):
            return self._simulate_joint_motion(
                resume_realtime=resume_realtime, **kwargs
            )
        else:
            return self._simulate_stored_commands(resume_realtime=resume_realtime)

    def _simulate_stored_commands(self, resume_realtime="question", plot=True):
        """
        Simulated stored commands on the controller.
        """
        sim = np.array(self.get_eval_result(f"robot.simulate_stored_commands()"))
        lin = np.array([self.cartesian.z_lin()] * len(sim))
        sim = np.vstack([lin, sim.T]).T
        if plot:
            if self._get_urdf() is not None:
                self.auto_update_simulation(False)
                self._urdf.sim.move_trajectory(sim)
                if resume_realtime == "question":
                    res = ""
                    while not res in ["y", "n"]:
                        res = input(
                            "Resume real time visualization of bernina robot in the hutch (y/n)?: "
                        )
                    if res == "y":
                        self.auto_update_simulation(True)
                else:
                    self.auto_update_simulation(resume_realtime)
        else:
            return sim

    def _simulate_spherical_motion(
        self,
        resume_realtime="question",
        t_det=None,
        gamma=None,
        delta=None,
        coordinates="joint",
        plot=True,
        rx_det=None,
        ry_det=None,
        rz_det=None,
    ):
        """
        Simulated motion in the spherical coordinate system using a linear moteion movel command to
        change the radius from point tcp_p_spherical[0] to tcp_p_spherical[1], followed
        by a circular motion along the circle given by the start point tcp_p_spherical[1],
        the intermediate point tcp_p_spherical[2] and the target tcp_p_spherical[3].

        simulate: True or False
        coordinates: "joint" or "cartesian"

        If simulate = True, an array of interpolated positions in either joint or cartesian
        coordinates is returned. Setting coordinates only has an effect, when the motion is simulated.
        """
        # Detector rotations only when given: a server older than them would
        # reject the keywords.
        det = "".join(f", {k}={_plain_value(k, v)!r}" for k, v in
                      (("rx_det", rx_det), ("ry_det", ry_det), ("rz_det", rz_det))
                      if v is not None)
        sim = np.array(
            self.get_eval_result(
                f"robot.move_spherical(r={t_det}, gamma={gamma}, delta={delta}{det}, simulate=True, coordinates='{coordinates}')"
            )
        )
        lin = np.array([self.cartesian.z_lin()] * len(sim))
        sim = np.vstack([lin, sim.T]).T
        if plot:
            if self._get_urdf() is not None:
                self.auto_update_simulation(False)
                self._urdf.sim.move_trajectory(sim)
                if resume_realtime == "question":
                    res = ""
                    while not res in ["y", "n"]:
                        res = input(
                            "Resume real time visualization of bernina robot in the hutch (y/n)?: "
                        )
                    if res == "y":
                        self.auto_update_simulation(True)
                else:
                    self.auto_update_simulation(resume_realtime)
        else:
            return sim

    def _simulate_joint_motion(
        self,
        resume_realtime="question",
        j1=None,
        j2=None,
        j3=None,
        j4=None,
        j5=None,
        j6=None,
        plot=True,
    ):
        """
        Simulated motion in the joint coordinate system.
        """
        sim = np.array(
            self.get_eval_result(
                f"robot.move_joint(j1={j1}, j2={j2}, j3={j3}, j4={j4}, j5={j5}, j6={j6}, simulate=True)"
            )
        )
        lin = np.array([self.cartesian.z_lin()] * 11)
        sim = np.vstack([lin, sim.T]).T
        if plot:
            if self._get_urdf() is not None:
                self.auto_update_simulation(False)
                self._urdf.sim.move_trajectory(sim)
                if resume_realtime == "question":
                    res = ""
                    while not res in ["y", "n"]:
                        res = input(
                            "Resume real time visualization of bernina robot in the hutch (y/n)?: "
                        )
                    if res == "y":
                        self.auto_update_simulation(True)
                else:
                    self.auto_update_simulation(resume_realtime)
        else:
            return sim

    def _simulate_cartesian_motion(
        self,
        resume_realtime="question",
        x=None,
        y=None,
        z=None,
        rx=None,
        ry=None,
        rz=None,
        coordinates="joint",
        plot=True,
    ):
        """
        Simulated motion in the cartesian coordinate system using a linear motion movel command to
        move from point tcp_p_spherical[0] to tcp_p_spherical[1].

        coordinates: "joint" or "cartesian"

        An array of interpolated positions in either joint or cartesian
        coordinates is returned. Setting coordinates only has an effect, when the motion is simulated.
        """
        sim = np.array(
            self.get_eval_result(
                f"robot.move_cartesian(x={x}, y={y}, z={z}, rx={rx}, ry={ry}, rz={rz}, simulate=True, coordinates='{coordinates}')"
            )
        )
        lin = np.array([self.cartesian.z_lin()] * 11)
        sim = np.vstack([lin, sim.T]).T
        if plot:
            if self._get_urdf() is not None:
                self.auto_update_simulation(False)
                self._urdf.sim.move_trajectory(sim)
                if resume_realtime == "question":
                    res = ""
                    while not res in ["y", "n"]:
                        res = input(
                            "Resume real time visualization of bernina robot in the hutch (y/n)?: "
                        )
                    if res == "y":
                        self.auto_update_simulation(True)
                else:
                    self.auto_update_simulation(resume_realtime)
        else:
            return sim

    def _simulate_current_pos(self):
        js = np.array(
            [
                self._cache["pos"][k]
                for k in ["z_lin", "j1", "j2", "j3", "j4", "j5", "j6"]
            ]
        )
        if np.any([j is None for j in js]):
            raise RobotError(
                "Some of the joint positions are None, check if the connection between server and robot is lost"
            )
        self._require_urdf()
        self._urdf.sim.pos = js
        self._urdf.sim._ensure_vis_running()
        self._urdf.sim.vis.step(0)

    def show(self):
        self._require_urdf()
        self._urdf.sim.show()
        if 'gps' in self._urdf.__dict__.keys():
            self._urdf.sim.vis.add(self._urdf.__dict__['gps'])

    ######## Visual model (lazy) ##########
    def _get_urdf(self):
        """The Swift visual model, built on first use; None if unavailable.

        A failure is remembered (``_urdf_error``) and not retried, so a broken
        visualization stack costs one message, not one per call."""
        if self._urdf is None and self._urdf_error is None:
            try:
                self._urdf = _build_urdf_robot(
                    "Tx200_Ceiling", jf_id=self.rc.jf_id() if self.rc else ""
                )
                if self.rc is not None and self.rc.vis_gps():
                    try:
                        self._urdf.__dict__["gps"] = _build_urdf_robot("GPS")
                        from epics import PV

                        self._gps_motors = [
                            PV(f"SARES22-GPS:MOT_{m}.RBV")
                            for m in ["TX", "TY", "RX", "NY_RY2TH", "MY_RYTH", "HEX_TX", "HEX_RX"]
                        ]
                    except Exception as e:
                        print(f"Adding visual model of GPS failed with {e}")
                self._auto_update_simulation_thread = Thread(
                    target=self._auto_updater_simulation, daemon=True
                )
                self._auto_update_simulation_thread.start()
            except Exception as e:
                self._urdf = None
                self._urdf_error = e
                print(f"Loading bernina URDF robot model failed with: {type(e).__name__}: {e}")
        return self._urdf

    def _require_urdf(self):
        if self._get_urdf() is None:
            raise RobotError(
                f"The visual robot model is not available ({self._urdf_error})."
            )

    ######## Helper functions ##########
    def _auto_updater_simulation(self):  #
        while True:
            gpss = None
            js = np.array(
                [
                    self._cache["pos"][k]
                    for k in ["z_lin", "j1", "j2", "j3", "j4", "j5", "j6"]
                ]
            )
            if np.any([j is None for j in js]):
                time.sleep(1)
                continue
            if "_gps_motors" in self.__dict__.keys():
                try:
                    gpss = np.array([m.value if not 'MOT_RX.RBV' in m.pvname else np.arctan(m.value / 1146) * 180 / np.pi for m in self._gps_motors ])
                except Exception as e:
                    print(e)
            if self.auto_update_simulation():
                change = False
                if not np.all(js.round(3) == self._urdf.sim.pos.round(3)):
                    self._urdf.sim.pos = js
                    change = True
                if (gpss is not None)&('gps' in self._urdf.__dict__.keys()):
                    if not np.all(gpss.round(3) == self._urdf.gps.sim.pos.round(3)):
                        self._urdf.gps.sim.pos = gpss
                        change = True
                if self._urdf.sim._vis_running() and change:
                    self._urdf.sim.vis.step(0)
            time.sleep(0.05)

    def _get_on_poll_info(self):
        cfg = self.get_eval_result("robot.on_poll_info()")
        self._info_fields = cfg["info"]
        self._config_fields = cfg["config"]

    def _do_update(self):
        self.get_eval_result("robot.doUpdate()")

    # ------------------------------------------------- server messages
    # The server sends its messages to every connected session. Shown are
    # those that concern everyone (EVENTS_ALWAYS_SHOWN) and, in the session
    # whose own command is running (or ended less than OWN_COMMAND_GRACE_S
    # ago -- the message can arrive just after the reply), all others.
    # robot_state changes (Ready/Busy/Paused) are never printed.
    EVENTS_ALWAYS_SHOWN = (
        "OVERRIDDEN",                    # remote safety switched off
        "safety check is active again",  # ... and on again
        "Working mode changed",          # keyswitch
        "Pendant switched to",           # pendant jog: queue discarded
        "Manual mode change",
        "Cancelling all stored movement",
    )
    EVENTS_SILENT = ("robot_state",)
    OWN_COMMAND_GRACE_S = 2.0
    #: Event kinds this client has no handler for, already reported once.
    #: Class-level on purpose: every session's client sees the same server,
    #: so the second one does not repeat what the first already said.
    _unknown_events_seen = set()
    _own_lock = threading.Lock()
    _own_active = 0
    _own_last_end = 0.0
    #: Set True to print every server message, as before.
    show_all_events = False

    @contextmanager
    def _own_command(self):
        """Mark a command of this session as running (for _show_event)."""
        with self._own_lock:
            self._own_active += 1
        try:
            yield
        finally:
            with self._own_lock:
                self._own_active -= 1
                self._own_last_end = time.time()

    def _show_event(self, name, value):
        if name in self.EVENTS_SILENT:
            return False
        if self.show_all_events or name == "stop":
            return True
        text = str(value)
        if any(key in text for key in self.EVENTS_ALWAYS_SHOWN):
            return True
        return (self._own_active > 0
                or time.time() - self._own_last_end < self.OWN_COMMAND_GRACE_S)

    def _on_event(self, name, value):
        if name == "polling":
            self._cache = value
        elif name == "state":
            self._info_fields_server["server_status"] = value
        elif name in ("reset_motion", "stop", "motion"):
            if self._show_event(name, value):
                print(value)
        elif name == "tree":
            self._tree = value
        elif name in self.EVENTS_SILENT and not self.show_all_events:
            pass
        else:
            self._check_disconnect_event(name, value)

    def _as_bool(self, s):
        return True if s == "true" else False if s == "false" else None

    def get_eval_result(self, cmd, update_value_time=0.05, timeout=1, background=True):
        with self._own_command():
            return self._get_eval_result(cmd, update_value_time, timeout, background)

    def _get_eval_result(self, cmd, update_value_time, timeout, background):
        if "info" in self.__dict__.keys():
            if self.info.server_status == "Busy":
                raise RobotError(
                    "The server is busy with a recording motion. To stop it, type: rob.stop()"
                )
        if background:
            cmd = cmd + "&"
        cid = self.pc.start_eval(f"{cmd}")
        t_start = time.time()
        while True:
            time.sleep(update_value_time)
            res = self.pc.get_result(cid)
            if res["status"] == "failed":
                raise RobotError(res["exception"])
            elif res["status"] == "aborted":
                raise RobotError(f"{cmd} was aborted")
            elif res["status"] == "completed":
                val = res["return"]
                break
            elif (time.time() - t_start) > timeout:
                raise RobotError(f"evaluation timeout reached")
        return val

    def _set_eval_cmd(
        self,
        cmd,
        stopper=None,
        hold=False,
        update_value_time=0.05,
        timeout=120,
        background=True,
        stopper_msg="",
    ):
        ch = Changer(
            target=cmd,
            changer=lambda cmd: self.get_eval_result(
                cmd, update_value_time, timeout, background=background
            ),
            hold=hold,
            stopper=stopper,
        )
        if stopper is not None:
            try:
                ch.wait()
            # Ctrl-C can arrive as SystemExit in an eco session (as handled
            # in eco.elements.adjustable); uncaught it escaped to IPython's
            # "use exit/quit/Ctrl-D" and left the server Busy with the move.
            except (KeyboardInterrupt, SystemExit):
                ch.stop()
                print(f"\nAborted change:\n{stopper_msg}")
        else:
            return ch

    def _check_disconnect_event(self, name, value):
        if name == "shell":
            if type(value) != str:
                return
            if "Update error" in value:
                for k, v in self._cache.items():
                    if type(v) == dict:
                        for k2 in self._cache[k].keys():
                            self._cache[k][k2] = None
                    else:
                        self._cache[k] = None
                self._cache["connected"] = False
                # Report, don't raise: raising here, in the SSE thread, only
                # made the client reconnect -- straight back into the same
                # message. The next polling event restores the cache.
                print(f"Robot server lost the controller: {value}")
        else:
            self._report_unknown_event(name, value)

    def _report_unknown_event(self, name, value):
        """An event kind this client has no handler for.

        Printing each one unconditionally, as this did, is how a 16 GB log
        happened: the server grew a "tree" event carrying the whole
        frame/tool tree and sent it on every update, and a headless status
        server wrote all of it to an uncapped file. The *kind* is worth
        knowing once - it usually means the server is newer than this
        client - but not once per update, and not at full payload size.
        """
        if self.show_all_events:
            print(name, value)
            return
        logger.debug("unhandled robot event %s: %s", name, value)
        if name in self._unknown_events_seen:
            return
        self._unknown_events_seen.add(name)
        text = str(value)
        if len(text) > 200:
            text = f"{text[:200]}... ({len(text)} chars)"
        print(f"robot: no handler for server event {name!r}: {text}\n"
              f"  (further {name!r} events silenced; set rob.show_all_events "
              "= True to see them)")
