"""Remote-motion corridors: which moves they allow, and plots of them.

In remote mode the robot server allows a motion only if one recorded
trajectory (a *corridor*, made with ``record_motion`` in manual mode) has a
sample near the start *and* a sample near the target, on every axis within
``remote_allowed_deltas``, with the same frame and tool (see
:meth:`eco.robots.bernina.BerninaRobot.remote_allowed`). This module repeats
that rule as a pure function -- :func:`explain` -- that also says *why* a
motion is refused (which corridor came closest, which axis was off by how
much), and draws the corridors:

* a 3-D view of the tool-point paths in the frame, with the band the
  gamma/delta tolerance allows around them,
* a polar sky map seen from the sample (angle gamma, radius 90 deg - delta,
  so straight up is the centre and the horizon the outer ring),
* a gamma/delta map zoomed onto the corridors.

It needs only numpy (and matplotlib for the plots), and nothing from the
robot driver, so the eco client can use it with the data it fetches from the
server (``rob.plot_corridors()``, ``rob.explain_remote_move(...)``).
tests/test_robot_corridors.py checks it against the server's own rule.
"""

from __future__ import annotations

import math

import numpy as np

AXES = {
    "spherical": ["r", "gamma", "delta", "rx_det", "ry_det", "rz_det"],
    "cartesian": ["x", "y", "z", "rx", "ry", "rz"],
    "joint": [f"j{i}" for i in range(1, 7)],
}
#: Compared modulo 360 deg, as on the server (bernina.ANGULAR_AXES).
ANGULAR = {"gamma", "delta", "rx", "ry", "rz", "rx_det", "ry_det", "rz_det"}
#: The server's fallbacks for axes its deltas setting does not list
#: (bernina.DEFAULT_REMOTE_ALLOWED_DELTAS).
DEFAULT_DELTAS = {
    "spherical": {"r": 50.0, "gamma": 1.0, "delta": 1.0,
                  "rx_det": 1.0, "ry_det": 1.0, "rz_det": 1.0},
    "cartesian": {"x": 1.0, "y": 1.0, "z": 1.0, "rx": 1.0, "ry": 1.0, "rz": 1.0},
    "joint": {f"j{i}": 1.0 for i in range(1, 7)},
}
#: Frame/tool transformation tolerance per component (bernina.DEFAULT_TRSF_TOLERANCE).
TRSF_TOLERANCE = 1.0
UNITS = {"r": "mm", "x": "mm", "y": "mm", "z": "mm"}


def _wrap(values):
    return (np.asarray(values, dtype=float) + 180.0) % 360.0 - 180.0


def deltas_for(stored, kind):
    """Tolerance per axis, as the server applies it."""
    stored = (stored or {}).get(kind, {})
    return {k: float(stored.get(k, DEFAULT_DELTAS[kind][k])) for k in AXES[kind]}


def corridors(recorded, kind="spherical"):
    """The recordings of one coordinate system as a list of dicts:
    index, path (N x columns), axes (the columns), frame, tool, frame_name,
    tool_name. A spherical recording from before the detector rotations has
    three columns."""
    entry = (recorded or {}).get(kind) or {}
    positions = entry.get("pos") or []
    out = []
    for i, pos in enumerate(positions):
        path = np.asarray(pos, dtype=float)
        if path.ndim != 2 or len(path) == 0:
            continue
        axes = AXES[kind][: path.shape[1]]

        def pick(key):
            values = entry.get(key) or []
            return values[i] if i < len(values) else None
        out.append({"index": i, "path": path, "axes": axes,
                    "frame": pick("frame"), "tool": pick("tool"),
                    "frame_name": pick("frame_name"),
                    "tool_name": pick("tool_name")})
    return out


def _closest(path, axes, pose, deltas):
    """The sample nearest to `pose` in units of the tolerance: (score,
    offsets). score < 1 means within tolerance on every axis."""
    want = np.array([pose.get(a, 0.0) for a in axes], dtype=float)
    tol = np.array([deltas[a] for a in axes], dtype=float)
    diff = path - want
    ang = np.array([a in ANGULAR for a in axes])
    diff[:, ang] = _wrap(diff[:, ang])
    ratio = np.abs(diff) / tol
    score = ratio.max(axis=1)
    best = int(np.argmin(score))
    offsets = {a: float(-diff[best, k]) for k, a in enumerate(axes)}
    return float(score[best]), offsets


def explain(recorded, stored_deltas, start, target, kind="spherical",
            frame_trsf=None, tool_trsf=None, frame_name=None, tool_name=None):
    """Would the server allow start -> target, and why (not)?

    `start`/`target` are dicts of axis values (server names: ``r``, not
    ``t_det``); missing axes count as 0, as on the server. Returns a dict:
    ``allowed``, ``deltas`` and ``corridors``, one entry per recording with
    ``usable`` (frame/tool match), ``reason`` (why not usable), and for
    ``start`` and ``target`` the ``score`` (< 1: near enough) and the
    ``offsets`` per axis from the closest sample (pose minus sample). With
    frame_trsf/tool_trsf None the transformations are not compared
    (the server compares them, except for joint motions).
    """
    deltas = deltas_for(stored_deltas, kind)
    result = {"allowed": False, "kind": kind, "deltas": deltas, "corridors": []}
    for c in corridors(recorded, kind):
        info = {"index": c["index"], "frame_name": c["frame_name"],
                "tool_name": c["tool_name"], "usable": True, "reason": None}
        if kind != "joint":
            for what, rec, cur, rec_name, cur_name in (
                    ("frame", c["frame"], frame_trsf, c["frame_name"], frame_name),
                    ("tool", c["tool"], tool_trsf, c["tool_name"], tool_name)):
                if cur is not None:
                    if rec is None or np.any(np.abs(np.asarray(rec, float)
                                                    - np.asarray(cur, float))
                                             >= TRSF_TOLERANCE):
                        info.update(usable=False,
                                    reason=f"recorded with another {what} "
                                           f"transformation ({rec})")
                if (cur_name is not None and rec_name not in (None, cur_name)):
                    info.update(usable=False,
                                reason=f"recorded with {what} {rec_name}, now {cur_name}")
        axes = c["axes"]
        if len(axes) < len(AXES[kind]):
            # legacy spherical recording: only for (near) zero rotation
            for pose_name, pose in (("start", start), ("target", target)):
                for a in AXES[kind][len(axes):]:
                    if abs(pose.get(a, 0.0)) >= deltas[a]:
                        info.update(usable=False,
                                    reason=f"recorded without detector rotation; "
                                           f"{pose_name} has {a}={pose.get(a, 0.0):.2f}")
        for pose_name, pose in (("start", start), ("target", target)):
            score, offsets = _closest(c["path"], axes, pose, deltas)
            info[pose_name] = {"score": score, "near": score < 1.0,
                               "offsets": offsets}
        if info["usable"] and info["start"]["near"] and info["target"]["near"]:
            result["allowed"] = True
        result["corridors"].append(info)
    return result


def _axis_text(axis, offset, tol):
    unit = UNITS.get(axis, "deg")
    name = "t_det (r)" if axis == "r" else axis
    return f"{name} off by {abs(offset):.2f} {unit} (tolerance {tol:g} {unit})"


def describe(result) -> str:
    """Human-readable form of :func:`explain`'s result."""
    kind, deltas = result["kind"], result["deltas"]
    found = result["corridors"]
    if not found:
        return f"No {kind} corridor is recorded."
    if result["allowed"]:
        ok = [c for c in found if c["usable"] and c["start"]["near"]
              and c["target"]["near"]]
        names = ", ".join(f"#{c['index']}" for c in ok)
        return f"Allowed in remote mode by {kind} corridor {names}."

    def badness(c):
        return (not c["usable"], max(c["start"]["score"], c["target"]["score"]))
    lines = [f"Not allowed in remote mode: no {kind} corridor covers both start "
             "and target."]
    for c in sorted(found, key=badness)[:3]:
        head = (f"  corridor #{c['index']} "
                f"({c['frame_name'] or '?'}/{c['tool_name'] or '?'}): ")
        if not c["usable"]:
            lines.append(head + c["reason"])
            continue
        parts = []
        for pose_name in ("start", "target"):
            p = c[pose_name]
            if p["near"]:
                parts.append(f"{pose_name} ok")
            else:
                worst = [a for a, off in p["offsets"].items()
                         if abs(off) >= deltas[a]]
                parts.append(f"{pose_name}: " + ", ".join(
                    _axis_text(a, p["offsets"][a], deltas[a]) for a in worst))
        lines.append(head + "; ".join(parts))
    return "\n".join(lines)


# ------------------------------------------------------------------ plots

def _xyz(r, gamma, delta):
    """Tool point in the frame (mm): as eco.robots.kinematics.sph2cart."""
    g, d = np.radians(gamma), np.radians(delta)
    return r * np.cos(d) * np.sin(g), r * np.sin(d), r * np.cos(d) * np.cos(g)


def _unwrap_about(values, centre):
    return centre + _wrap(np.asarray(values, float) - centre)


def coverage_mask(found, deltas, gamma_grid, delta_grid, gamma_centre=0.0):
    """Boolean (len(delta_grid), len(gamma_grid)) per corridor: where a pose
    is near some sample in gamma and delta (other axes not considered).
    `gamma_grid` is an evenly spaced, unwrapped gamma axis around
    `gamma_centre`. For display: each sample fills its tolerance rectangle
    on the grid."""
    g0, gstep = float(gamma_grid[0]), float(gamma_grid[1] - gamma_grid[0])
    d0, dstep = float(delta_grid[0]), float(delta_grid[1] - delta_grid[0])
    ng, nd = len(gamma_grid), len(delta_grid)
    dg, dd = deltas["gamma"], deltas["delta"]
    masks = []
    for c in found:
        p = c["path"]
        gs = _unwrap_about(p[:, c["axes"].index("gamma")], gamma_centre)
        ds = p[:, c["axes"].index("delta")]
        m = np.zeros((nd, ng), bool)
        for g, d in zip(gs, ds):
            i0 = max(int(np.ceil((g - dg - g0) / gstep)), 0)
            i1 = min(int(np.floor((g + dg - g0) / gstep)) + 1, ng)
            j0 = max(int(np.ceil((d - dd - d0) / dstep)), 0)
            j1 = min(int(np.floor((d + dd - d0) / dstep)) + 1, nd)
            if i0 < i1 and j0 < j1:
                m[j0:j1, i0:i1] = True
        masks.append(m)
    return masks


def plot_corridors(recorded, stored_deltas, kind="spherical", current=None,
                   target=None, frame_name=None, tool_name=None, title=None,
                   fig=None):
    """Draw the recorded corridors of one coordinate system.

    spherical: 3-D tool-point paths with the allowed gamma/delta band, a
    polar sky map and a zoomed gamma/delta map, plus a table of each
    corridor's other axes. cartesian: 3-D tool-point paths. joint: each
    joint along each recording. `current`/`target` (dicts of axis values,
    server names) are marked. Corridors recorded with another frame/tool
    name than `frame_name`/`tool_name` are drawn dashed.
    Returns the figure.
    """
    import matplotlib.pyplot as plt

    deltas = deltas_for(stored_deltas, kind)
    found = corridors(recorded, kind)
    colors = plt.rcParams["axes.prop_cycle"].by_key()["color"]

    def color(i):
        return colors[i % len(colors)]

    def style(c):
        other = ((frame_name and c["frame_name"] not in (None, frame_name))
                 or (tool_name and c["tool_name"] not in (None, tool_name)))
        return "--" if other else "-"

    if fig is None:
        fig = plt.figure(figsize=(15, 9) if kind == "spherical" else (10, 7))
    fig.suptitle(title or f"Remote-motion corridors ({kind}), "
                          f"{len(found)} recorded")
    if not found:
        fig.text(0.5, 0.5, f"No {kind} corridor recorded.", ha="center")
        return fig

    if kind == "joint":
        axs = fig.subplots(2, 3, sharex=True)
        for k, ax in enumerate(axs.flat):
            a = AXES["joint"][k]
            for c in found:
                y = c["path"][:, k]
                s = np.linspace(0, 1, len(y))
                ax.fill_between(s, y - deltas[a], y + deltas[a],
                                color=color(c["index"]), alpha=0.2)
                ax.plot(s, y, style(c), color=color(c["index"]),
                        label=f"#{c['index']}")
            for pose, marker in ((current, "o"), (target, "*")):
                if pose and a in pose:
                    ax.axhline(pose[a], color="k", lw=0.8,
                               ls=":" if marker == "o" else "-.")
            ax.set_title(f"{a} (deg)")
        axs.flat[0].legend(fontsize="small")
        for ax in axs[-1]:
            ax.set_xlabel("fraction of recording")
        return fig

    # --- 3-D view (both cartesian and spherical) --------------------------
    if kind == "spherical":
        gs = fig.add_gridspec(2, 3, height_ratios=[3, 1.2])
        ax3 = fig.add_subplot(gs[0, 0], projection="3d")
    else:
        ax3 = fig.add_subplot(111, projection="3d")

    def to_plot(x, y, z):          # beam (z) left-right, x depth, y up
        return z, x, y

    radii = []
    for c in found:
        p, axes = c["path"], c["axes"]
        if kind == "spherical":
            r, g, d = (p[:, axes.index(a)] for a in ("r", "gamma", "delta"))
            radii.append(np.median(r))
            ax3.plot(*to_plot(*_xyz(r, g, d)), style(c), color=color(c["index"]),
                     lw=2.5, label=f"#{c['index']}")
            for sg, sd in ((1, 1), (1, -1), (-1, 1), (-1, -1)):
                ax3.plot(*to_plot(*_xyz(r, g + sg * deltas["gamma"],
                                        d + sd * deltas["delta"])),
                         color=color(c["index"]), lw=0.6, alpha=0.6)
        else:
            x, y, z = (p[:, axes.index(a)] for a in ("x", "y", "z"))
            ax3.plot(*to_plot(x, y, z), style(c), color=color(c["index"]), lw=2.5,
                     label=f"#{c['index']}")
    for pose, marker, label in ((current, "o", "current"), (target, "*", "target")):
        if not pose:
            continue
        if kind == "spherical":
            pt = _xyz(pose.get("r", 0.0), pose.get("gamma", 0.0), pose.get("delta", 0.0))
        else:
            pt = (pose.get("x", 0.0), pose.get("y", 0.0), pose.get("z", 0.0))
        ax3.scatter(*to_plot(*pt), marker=marker, s=90, color="k", label=label)
    if kind == "spherical":
        ax3.scatter([0], [0], [0], marker="x", color="k", s=40)
        rr = float(np.median(radii))
        u, v = np.meshgrid(np.linspace(-180, 180, 37), np.linspace(-90, 90, 19))
        ax3.plot_wireframe(*to_plot(*_xyz(rr, u, v)), color="0.85", lw=0.4)
        ax3.quiver(0, 0, 0, rr * 0.4, 0, 0, color="0.4", lw=1)   # beam, +z
    ax3.set_xlabel("z (beam, mm)")
    ax3.set_ylabel("x (mm)")
    ax3.set_zlabel("y (up, mm)")
    ax3.set_title("tool point in the frame" + (f" {frame_name}" if frame_name else ""))
    ax3.legend(fontsize="small", loc="upper left")

    try:
        ax3.set_box_aspect((1, 1, 1))
    except Exception:
        pass
    if kind != "spherical":
        return fig

    # --- gamma/delta coverage --------------------------------------------
    gi = lambda c: c["axes"].index("gamma")
    di = lambda c: c["axes"].index("delta")
    centre = float(np.degrees(np.angle(np.mean(
        [np.exp(1j * np.radians(c["path"][:, gi(c)])).mean() for c in found]))))
    g_all = np.concatenate([_unwrap_about(c["path"][:, gi(c)], centre) for c in found])
    d_all = np.concatenate([c["path"][:, di(c)] for c in found])
    for pose in (current, target):
        if pose:
            g_all = np.append(g_all, _unwrap_about(pose.get("gamma", 0.0), centre))
            d_all = np.append(d_all, pose.get("delta", 0.0))
    pad_g = max(3 * deltas["gamma"], 2.0)
    pad_d = max(3 * deltas["delta"], 2.0)
    step = max(min(deltas["gamma"], deltas["delta"]) / 10.0, 0.02)
    span = max(np.ptp(g_all) + 2 * pad_g, np.ptp(d_all) + 2 * pad_d)
    step = max(step, span / 1500.0)          # at most ~1500 cells per axis
    g_grid = np.arange(g_all.min() - pad_g, g_all.max() + pad_g + step, step)
    d_grid = np.arange(d_all.min() - pad_d, d_all.max() + pad_d + step, step)
    masks = coverage_mask(found, deltas, g_grid, d_grid, centre)

    axp = fig.add_subplot(gs[0, 1], projection="polar")
    axm = fig.add_subplot(gs[0, 2])
    from matplotlib.colors import ListedColormap
    T, R = np.meshgrid(np.radians(g_grid), 90.0 - d_grid)
    G, D = np.meshgrid(g_grid, d_grid)
    for c, m in zip(found, masks):
        cmap = ListedColormap([color(c["index"])])
        shown = np.ma.masked_where(~m, np.ones_like(G))
        axm.pcolormesh(G, D, shown, cmap=cmap, alpha=0.25, shading="auto")
        axp.pcolormesh(T, R, shown, cmap=cmap, alpha=0.25, shading="auto")
        g = _unwrap_about(c["path"][:, gi(c)], centre)
        d = c["path"][:, di(c)]
        axm.plot(g, d, style(c), color=color(c["index"]), lw=2, label=f"#{c['index']}")
        axp.plot(np.radians(g), 90.0 - d, style(c), color=color(c["index"]), lw=2)
    for pose, marker, label in ((current, "o", "current"), (target, "*", "target")):
        if pose:
            g = float(_unwrap_about(pose.get("gamma", 0.0), centre))
            d = pose.get("delta", 0.0)
            axm.plot(g, d, marker, color="k", ms=9, label=label)
            axp.plot(math.radians(g), 90.0 - d, marker, color="k", ms=9)
    axm.set_xlabel("gamma (deg)")
    axm.set_ylabel("delta (deg)")
    axm.set_title(f"allowed band: gamma ±{deltas['gamma']:g}°, "
                  f"delta ±{deltas['delta']:g}°")
    axm.grid(alpha=0.3)
    axm.legend(fontsize="small", loc="upper right")
    axm.set_xlim(g_grid[0], g_grid[-1])
    axm.set_ylim(d_grid[0], d_grid[-1])
    axp.set_theta_zero_location("N")      # gamma 0 = along the beam
    axp.set_theta_direction(-1)
    axp.set_rlim(0, max(90.0, float(90.0 - d_all.min() + pad_d)))
    axp.set_title("sky map from the sample\nangle gamma, radius 90° − delta",
                  fontsize="medium")

    # --- other axes per corridor ------------------------------------------
    axt = fig.add_subplot(gs[1, :])
    axt.axis("off")
    rows = []
    for c in found:
        p, axes = c["path"], c["axes"]

        def rng(a):
            if a not in axes:
                return "0 (not recorded)"
            v = p[:, axes.index(a)]
            if a in ANGULAR:     # a corridor across +-180 deg in one piece
                mid = float(np.degrees(np.angle(np.exp(1j * np.radians(v)).mean())))
                v = _unwrap_about(v, mid)
            return f"{v.min():.1f} … {v.max():.1f}"
        rows.append([f"#{c['index']}", f"{c['frame_name'] or '?'} / {c['tool_name'] or '?'}",
                     rng("r"), rng("gamma"), rng("delta"), rng("rx_det"),
                     rng("ry_det"), rng("rz_det"), str(len(p))])
    cols = ["corridor", "frame / tool", f"t_det (±{deltas['r']:g} mm)",
            "gamma", "delta", f"rx_det (±{deltas['rx_det']:g}°)",
            f"ry_det (±{deltas['ry_det']:g}°)", f"rz_det (±{deltas['rz_det']:g}°)",
            "samples"]
    table = axt.table(cellText=rows, colLabels=cols, loc="center", cellLoc="center")
    table.auto_set_font_size(False)
    table.set_fontsize(8)
    fig.tight_layout()
    return fig
