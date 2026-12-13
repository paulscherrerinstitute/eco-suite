"""Predicting the arm's joint configuration: wrist singularity and big swings.

The TX200 has a spherical wrist: at ``j5 = 0`` the axes of j4 and j6 line up
(the wrist singularity). A straight-line or circular move (``movel``/``movec``,
which the spherical moves are made of) that passes close to it can make j4
and j6 turn by up to ~180 deg while the tool hardly moves -- the large,
unexpected configuration changes seen in practice. Two tools here:

1. :func:`analyze_joint_path` looks at a planned joint path, as the
   controller computes it for ``simulate`` (``robot.move_spherical(...,
   simulate=True, coordinates="joint")``), and flags a wrist passing through
   or near the singularity, joints swinging much further than the move, and
   joint limits nearby, and the arm stretching out (j3 = 0, the elbow
   singularity at the edge of the reach). The client runs it before a move
   (``rob.preview_motion``, ``rob.motion_preview``). Exact as far as the
   controller's simulation is: no model involved.

2. :class:`ArmModel` is an offline kinematic model of the TX200 (joint
   conventions of the bernina_urdf model, which eco animates with the real
   joint values) with numeric inverse kinematics, for *maps*: how close the
   wrist gets to the singularity over a gamma/delta grid
   (:func:`wrist_map`). Its flange offset and the frame are calibrated
   against the controller (:func:`calibrate`), whose residual says how far
   the model can be trusted.

numpy only (scipy for the calibration fit); nothing from the robot driver.
"""

from __future__ import annotations

import math

import numpy as np

from .kinematics import rotation_matrix, sph2cart

JOINTS = ["j1", "j2", "j3", "j4", "j5", "j6"]
#: Joint limits (deg), from the TX200 URDF (bernina_urdf). The controller's
#: own software limits may be narrower.
JOINT_LIMITS = {"j1": (-170.0, 170.0), "j2": (-137.5, 137.5),
                "j3": (-150.1, 150.1), "j4": (-269.9, 269.9),
                "j5": (-104.9, 119.7), "j6": (-269.9, 269.9)}

#: analyze_joint_path thresholds (deg).
WRIST_NEAR_DEG = 5.0          # |j5| below this: close to the singularity
ELBOW_NEAR_DEG = 3.0          # |j3| below this: arm (almost) stretched
SWING_DEG = 90.0              # j4/j6 (or any joint) turning more than this
STEP_JUMP_DEG = 30.0          # between two neighbouring path samples
LIMIT_MARGIN_DEG = 5.0


# --------------------------------------------------------- path analysis

def analyze_joint_path(path, limits=None, wrist_near=WRIST_NEAR_DEG,
                       swing=SWING_DEG, step_jump=STEP_JUMP_DEG,
                       limit_margin=LIMIT_MARGIN_DEG):
    """Check a planned joint path (N x 6, deg, j1..j6).

    Returns ``{"warnings": [...], "joints": {j: {start, end, min, max,
    travel}}, "min_abs_j5": ..., "wrist_flip": bool}``. No warnings means
    nothing unusual: no wrist singularity on the way, no joint swinging
    more than `swing` deg or jumping more than `step_jump` between
    samples, no joint within `limit_margin` of its limit.
    """
    p = np.asarray(path, dtype=float)
    if p.ndim != 2 or p.shape[1] < 6 or len(p) < 2:
        return {"warnings": [], "joints": {}, "min_abs_j5": None,
                "wrist_flip": False}
    p = p[:, -6:]                      # a leading linear-axis column is dropped
    limits = limits or JOINT_LIMITS
    warnings = []
    joints = {}
    for k, j in enumerate(JOINTS):
        col = p[:, k]
        steps = np.abs(np.diff(col))
        joints[j] = {"start": float(col[0]), "end": float(col[-1]),
                     "min": float(col.min()), "max": float(col.max()),
                     "travel": float(steps.sum()),
                     "max_step": float(steps.max())}
    j5 = p[:, 4]
    flip = bool(j5.max() > 0 > j5.min())      # both sides of j5 = 0
    min_abs_j5 = float(np.abs(j5).min())
    if flip:
        warnings.append(
            f"the wrist passes through the singularity (j5 changes sign, "
            f"{j5[0]:.1f} -> {j5[-1]:.1f} deg): j4/j6 can turn by up to 180 deg")
    elif min_abs_j5 < wrist_near:
        warnings.append(f"the wrist comes close to the singularity "
                        f"(|j5| down to {min_abs_j5:.1f} deg)")
    j3 = p[:, 2]
    if j3.max() > 0 > j3.min():
        warnings.append(f"the arm passes through its stretched position (j3 "
                        f"changes sign, {j3[0]:.1f} -> {j3[-1]:.1f} deg): elbow "
                        "configuration change, j2/j3 can move fast")
    elif np.abs(j3).min() < ELBOW_NEAR_DEG:
        warnings.append(f"the arm is almost stretched (|j3| down to "
                        f"{np.abs(j3).min():.1f} deg): edge of the reach")
    for j, info in joints.items():
        net = abs(info["end"] - info["start"])
        if info["travel"] > swing:
            warnings.append(f"{j} turns {info['travel']:.0f} deg"
                            + (f" (net {net:.0f} deg)" if info["travel"] - net > 5 else ""))
        elif info["max_step"] > step_jump:
            warnings.append(f"{j} jumps {info['max_step']:.0f} deg between two "
                            "samples of the path")
        lo, hi = limits[j]
        if info["min"] < lo + limit_margin or info["max"] > hi - limit_margin:
            warnings.append(f"{j} comes within {limit_margin:g} deg of its limit "
                            f"({info['min']:.1f} … {info['max']:.1f}, limit "
                            f"{lo:g} … {hi:g})")
    return {"warnings": warnings, "joints": joints, "min_abs_j5": min_abs_j5,
            "wrist_flip": flip}


def describe_path(result) -> str:
    lines = []
    if result["warnings"]:
        lines.append("Predicted arm motion:")
        lines += [f"  - {w}" for w in result["warnings"]]
    else:
        lines.append("Predicted arm motion: nothing unusual.")
    if result["joints"]:
        lines.append("  joint   start     end    travel")
        for j, i in result["joints"].items():
            lines.append(f"  {j}  {i['start']:8.1f} {i['end']:8.1f} {i['travel']:8.1f}")
    return "\n".join(lines)


# ------------------------------------------------------- offline model

def _rot(axis, angle_deg):
    a = math.radians(angle_deg)
    x, y, z = np.asarray(axis, float) / np.linalg.norm(axis)
    c, s = math.cos(a), math.sin(a)
    C = 1 - c
    return np.array([[c + x * x * C, x * y * C - z * s, x * z * C + y * s],
                     [y * x * C + z * s, c + y * y * C, y * z * C - x * s],
                     [z * x * C - y * s, z * y * C + x * s, c + z * z * C]])


def _hom(R=None, p=None):
    T = np.eye(4)
    if R is not None:
        T[:3, :3] = R
    if p is not None:
        T[:3, 3] = p
    return T


def trsf_to_matrix(trsf):
    """VAL3 trsf (x, y, z mm; rx, ry, rz deg; R = Rx.Ry.Rz) -> 4x4."""
    x, y, z, rx, ry, rz = (float(v) for v in trsf)
    return _hom(np.array(rotation_matrix(rx, ry, rz)), [x, y, z])


def matrix_to_trsf(T):
    R = T[:3, :3]
    ry = math.degrees(math.asin(max(-1.0, min(1.0, R[0, 2]))))
    if abs(R[0, 2]) < 1 - 1e-9:
        rx = math.degrees(math.atan2(-R[1, 2], R[2, 2]))
        rz = math.degrees(math.atan2(-R[0, 1], R[0, 0]))
    else:                                  # gimbal lock: put it all in rz
        rx = 0.0
        rz = math.degrees(math.atan2(R[1, 0], R[1, 1]))
    return [float(T[0, 3]), float(T[1, 3]), float(T[2, 3]), rx, ry, rz]


def _pose_error(T, T_goal):
    """6-vector (mm, rad*1000 so 1 mrad ~ 1 mm) between two poses."""
    dp = T_goal[:3, 3] - T[:3, 3]
    Rerr = T_goal[:3, :3] @ T[:3, :3].T
    angle = math.acos(max(-1.0, min(1.0, (np.trace(Rerr) - 1) / 2)))
    if angle < 1e-9:
        w = np.zeros(3)
    else:
        w = angle / (2 * math.sin(angle)) * np.array(
            [Rerr[2, 1] - Rerr[1, 2], Rerr[0, 2] - Rerr[2, 0],
             Rerr[1, 0] - Rerr[0, 1]])
    return np.concatenate([dp, 1000.0 * w])


class ArmModel:
    """TX200 kinematics with the joint conventions of bernina_urdf
    (``tx200_ceiling.urdf``: the robot hanging from the rail), in mm.

    ``flange_offset`` (mm, wrist centre to flange along the last axis) and
    ``flange_rz`` (deg, the flange's rotation about it) are not in the
    URDF, which is a visual model; :func:`calibrate` fits them. ``base``
    maps the robot base to the frame poses are given in.
    """

    #: (origin xyz mm, axis) per joint, base_link onwards, from the URDF.
    CHAIN = [((0.0, 0.0, 3920.0), (0, 0, -1)),
             ((-250.0, 0.0, -642.0), (0, 1, 0)),
             ((0.0, 0.0, -950.0), (0, 1, 0)),
             ((0.0, 0.0, 0.0), (0, 0, -1)),
             ((0.0, 0.0, -800.0), (0, 1, 0)),
             ((0.0, 0.0, 0.0), (0, 0, -1))]

    def __init__(self, flange_offset=250.0, flange_rz=0.0, base=None,
                 limits=None):
        self.flange_offset = float(flange_offset)
        self.flange_rz = float(flange_rz)
        self.base = np.eye(4) if base is None else np.asarray(base, float)
        self.limits = dict(limits or JOINT_LIMITS)

    def _flange_local(self):
        # along the last axis, which points out of the wrist (-z of link 6);
        # flange z out of the flange.
        return _hom(_rot((1, 0, 0), 180.0) @ _rot((0, 0, 1), self.flange_rz),
                    [0.0, 0.0, -self.flange_offset])

    def frames(self, q):
        """Pose of each joint (before its rotation) and of the flange."""
        T = np.eye(4)
        out = []
        for (origin, axis), angle in zip(self.CHAIN, q):
            T = T @ _hom(p=origin)
            out.append((T.copy(), T[:3, :3] @ np.asarray(axis, float)))
            T = T @ _hom(_rot(axis, angle))
        return out, T @ self._flange_local()

    def flange(self, q):
        return self.frames(q)[1]

    def tool_pose(self, q, tool_trsf):
        """Tool pose in the calibrated frame (4x4)."""
        return np.linalg.inv(self.base) @ self.flange(q) @ trsf_to_matrix(tool_trsf)

    def jacobian(self, q):
        joints, T = self.frames(q)
        p_end = T[:3, 3]
        J = np.zeros((6, 6))
        for k, (Tk, axis) in enumerate(joints):
            J[:3, k] = np.cross(axis, p_end - Tk[:3, 3])
            J[3:, k] = 1000.0 * axis
        return J * math.pi / 180.0          # per degree

    def ik(self, flange_goal, seed, max_iter=300, tol=0.01):
        """Joints (deg) putting the flange at `flange_goal` (4x4, robot base),
        found from `seed` by damped least squares with adaptive damping
        (Levenberg-Marquardt) -- so the solution of the same configuration
        as the seed, as the controller's movel tracks it. `tol` in mm (and
        mrad). Returns (q, converged)."""
        q = np.asarray(seed, dtype=float).copy()
        err = _pose_error(self.flange(q), flange_goal)
        cost = float(err @ err)
        lam = 1.0
        for _ in range(max_iter):
            if np.abs(err).max() < tol:
                return q, True
            J = self.jacobian(q)
            A = J.T @ J
            g = J.T @ err
            while True:
                dq = np.linalg.solve(A + lam * np.diag(np.diag(A) + 1e-9), g)
                step = np.abs(dq).max()
                if step > 10.0:
                    dq *= 10.0 / step
                q_new = q + dq
                err_new = _pose_error(self.flange(q_new), flange_goal)
                cost_new = float(err_new @ err_new)
                if cost_new < cost:
                    q, err, cost = q_new, err_new, cost_new
                    lam = max(lam / 3.0, 1e-7)
                    break
                lam *= 5.0
                if lam > 1e8:
                    return q, bool(np.abs(err).max() < 10 * tol)
        return q, bool(np.abs(err).max() < 10 * tol)

    def within_limits(self, q, margin=0.0):
        return all(self.limits[j][0] + margin <= v <= self.limits[j][1] - margin
                   for j, v in zip(JOINTS, q))


def calibrate(pairs, tool_trsf, model=None, fit_flange=True):
    """Fit the frame (``model.base``) and, if `fit_flange`, the flange
    offset and rotation to pairs of (joints j1..j6, tool pose in the frame
    as VAL3 x y z rx ry rz) computed by the controller.

    Returns (model, residual) with residual = {"position_mm": max,
    "angle_deg": max} over all pairs: the model reproduces the controller's
    kinematics to that accuracy near those poses.
    """
    from scipy.optimize import least_squares

    model = model or ArmModel()
    pairs = [(np.asarray(q, float)[-6:], np.asarray(p, float)) for q, p in pairs]
    T_tool = trsf_to_matrix(tool_trsf)

    def base_from_first(m):
        q0, p0 = pairs[0]
        return m.flange(q0) @ T_tool @ np.linalg.inv(trsf_to_matrix(p0))

    def unpack(x):
        m = ArmModel(model.flange_offset + (x[6] if fit_flange else 0.0),
                     model.flange_rz + (x[7] if fit_flange else 0.0),
                     limits=model.limits)
        m.base = base0 @ trsf_to_matrix(x[:6])
        return m

    def residuals(x):
        m = unpack(x)
        return np.concatenate([_pose_error(m.tool_pose(q, tool_trsf),
                                           trsf_to_matrix(p)) for q, p in pairs])

    base0 = base_from_first(model)
    x0 = np.zeros(8 if fit_flange else 6)
    fit = least_squares(residuals, x0, x_scale="jac")
    fitted = unpack(fit.x)
    errs = np.array([_pose_error(fitted.tool_pose(q, tool_trsf),
                                 trsf_to_matrix(p)) for q, p in pairs])
    residual = {"position_mm": float(np.abs(errs[:, :3]).max()),
                "angle_deg": float(np.degrees(np.abs(errs[:, 3:]).max() / 1000.0)),
                "pairs": len(pairs)}
    return fitted, residual


def flange_goal_spherical(model, tool_trsf, r, gamma, delta, rx_det=0.0,
                          ry_det=0.0, rz_det=0.0):
    """Flange pose (robot base) that puts the tool at a spherical pose."""
    cart = sph2cart(r=r, gamma=gamma, delta=delta, rx_det=rx_det,
                    ry_det=ry_det, rz_det=rz_det, return_dict=True)
    T_point = trsf_to_matrix([cart[k] for k in ("x", "y", "z", "rx", "ry", "rz")])
    return model.base @ T_point @ np.linalg.inv(trsf_to_matrix(tool_trsf))


def wrist_map(model, tool_trsf, seed, gammas, deltas, r, rx_det=0.0, ry_det=0.0,
              rz_det=0.0, start=None):
    """j5 (deg) over a gamma x delta grid at fixed r and detector rotation,
    solved from `seed` (the current joints) and continued from neighbour to
    neighbour, as a move from the current pose would track it. NaN where no
    solution was found or a joint limit is exceeded. `start` (gamma, delta)
    is where the seed is, so the walk starts there. Returns (j5 array
    [len(deltas), len(gammas)], joints array [..., 6])."""
    gammas, deltas = np.asarray(gammas, float), np.asarray(deltas, float)
    j5 = np.full((len(deltas), len(gammas)), np.nan)
    qs = np.full((len(deltas), len(gammas), 6), np.nan)
    if start is None:
        gi0, di0 = len(gammas) // 2, len(deltas) // 2
    else:
        gi0 = int(np.argmin(np.abs(gammas - start[0])))
        di0 = int(np.argmin(np.abs(deltas - start[1])))
    # Breadth-first from the start cell: each cell seeded by a solved neighbour.
    from collections import deque
    todo = deque([(di0, gi0, np.asarray(seed, float)[-6:])])
    seen = {(di0, gi0)}
    while todo:
        di, gi, q_seed = todo.popleft()
        goal = flange_goal_spherical(model, tool_trsf, r, gammas[gi], deltas[di],
                                     rx_det, ry_det, rz_det)
        q, ok = model.ik(goal, q_seed)
        if not ok or not model.within_limits(q):
            continue
        j5[di, gi] = q[4]
        qs[di, gi] = q
        for dd, dg in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            n = (di + dd, gi + dg)
            if 0 <= n[0] < len(deltas) and 0 <= n[1] < len(gammas) and n not in seen:
                seen.add(n)
                todo.append((n[0], n[1], q))
    return j5, qs


def plot_wrist_map(gammas, deltas, j5, current=None, recorded=None,
                   stored_deltas=None, near=WRIST_NEAR_DEG, title=None, ax=None):
    """|j5| over gamma/delta, the singularity (j5 = 0) as a black line and
    the |j5| < `near` band hatched; corridors from `recorded` on top."""
    import matplotlib.pyplot as plt

    if ax is None:
        fig, ax = plt.subplots(figsize=(9, 6))
    G, D = np.meshgrid(gammas, deltas)
    mesh = ax.pcolormesh(G, D, np.abs(j5), cmap="viridis_r", shading="auto",
                         vmin=0, vmax=max(30.0, 3 * near))
    ax.figure.colorbar(mesh, ax=ax, label="|j5| (deg): distance to the wrist singularity")
    if np.isfinite(j5).any():
        ax.contour(G, D, j5, levels=[0.0], colors="k", linewidths=2)
        ax.contourf(G, D, np.abs(j5), levels=[0, near], colors="none",
                    hatches=["//"])
    unreachable = ~np.isfinite(j5)
    if unreachable.any():
        ax.contourf(G, D, unreachable.astype(float), levels=[0.5, 1.5],
                    colors=["0.6"], alpha=0.6)
    if recorded is not None:
        from . import corridors as cor
        for c in cor.corridors(recorded, "spherical"):
            p = c["path"]
            g = cor._unwrap_about(p[:, 1], float(np.mean(gammas)))
            ax.plot(g, p[:, 2], "w-", lw=2.5)
            ax.plot(g, p[:, 2], "-", lw=1.2, label=f"corridor #{c['index']}")
    if current:
        ax.plot(current[0], current[1], "o", color="r", ms=9, label="current")
    ax.set_xlabel("gamma (deg)")
    ax.set_ylabel("delta (deg)")
    ax.set_title(title or "Wrist singularity (black line: j5 = 0; hatched: "
                          f"|j5| < {near:g}°; grey: no solution)")
    if ax.get_legend_handles_labels()[0]:
        ax.legend(fontsize="small", loc="upper right")
    return ax.figure
