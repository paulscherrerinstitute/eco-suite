"""Figures for docs/robot_remote_safety.md, computed by the real whitelist code.

Records one spherical corridor on the simulated controller with
``record_motion`` and then asks ``BerninaRobot.remote_allowed`` -- the
function the server runs before every remote motion -- which requested
targets it accepts. Nothing is drawn by hand, so the figures stay true to the
code; rerun after changing tolerances:

    PYTHONPATH=<checkout> <bpy312 python> scripts/make_robot_safety_figures.py

Writes docs/images/robot_safety_corridor.svg and
docs/images/robot_safety_zoom.svg.
"""

from __future__ import annotations

import logging
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

from eco.robots import SPHERICAL_AXES, connect_bernina_robot, sph2cart  # noqa: E402
from eco.robots.bernina import CARTESIAN_AXES  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "docs" / "images"

PATH_COLOR = "#0071bc"
OK_COLOR = "#2e8b57"
NO_COLOR = "#c0392b"
GRID_COLOR = "#d0d7de"
TEXT_COLOR = "#1a1a1a"

plt.rcParams.update({
    "svg.fonttype": "none",       # text stays text: editable, searchable
    "font.family": "sans-serif",
    "font.size": 10,
    "axes.edgecolor": TEXT_COLOR,
    "axes.labelcolor": TEXT_COLOR,
    "xtick.color": TEXT_COLOR,
    "ytick.color": TEXT_COLOR,
    "figure.facecolor": "white",  # a white card: readable in light and dark
    "axes.facecolor": "white",
})


def recorded_robot():
    """A simulated robot with one recorded corridor: gamma 20 -> 60, delta 5 -> 15."""
    robot = connect_bernina_robot(simulated=True)
    robot.setup()
    start = sph2cart(r=3000, gamma=20, delta=5)
    robot.link.transport.cartesian = [start[k] for k in CARTESIAN_AXES]
    robot.update()
    robot.working_mode = "manual"
    robot.record_motion(gamma=60, delta=15)
    path = np.array(robot.remote_allowed_recorded()["spherical"]["pos"][-1])
    return robot, path


def allowed(robot, start, target):
    return robot.remote_allowed(
        dict(zip(SPHERICAL_AXES, start)), dict(zip(SPHERICAL_AXES, target)),
        robot.frame_trsf, robot.tool_trsf, "spherical",
        frame_name=robot.frame(), tool_name=robot.tool())


def corridor_figure(robot, path):
    start = path[0]
    gammas = np.arange(10, 70.01, 0.25)
    deltas = np.arange(0, 20.01, 0.1)
    ok = np.array([[allowed(robot, start, [start[0], g, d, 0, 0, 0])
                    for g in gammas] for d in deltas])

    fig, ax = plt.subplots(figsize=(8.2, 4.0), dpi=100)
    ax.contourf(gammas, deltas, ok.astype(float), levels=[0.5, 1.5],
                colors=[OK_COLOR], alpha=0.35)
    ax.plot(path[:, 1], path[:, 2], color=PATH_COLOR, lw=1.6,
            label="recorded corridor (101 samples)")
    ax.plot(*start[1:3], "o", color=PATH_COLOR, ms=7)
    ax.annotate("current pose = start of the\nrecording", start[1:3],
                xytext=(11, 13), color=TEXT_COLOR,
                arrowprops={"arrowstyle": "->", "color": TEXT_COLOR})

    # (target, label, label offset in points)
    examples = [((40, 10), "along the corridor", (8, -16)),
                ((60, 15), "its end", (-20, 12)),
                ((40, 14), "4 deg off it", (8, 6)),
                ((66, 15), "6 deg beyond\nits end", (-30, -32))]
    for (g, d), text, offset in examples:
        good = allowed(robot, start, [start[0], g, d, 0, 0, 0])
        ax.plot(g, d, "s" if good else "X", color=OK_COLOR if good else NO_COLOR,
                ms=9, mec="white")
        ax.annotate(f"{text}: {'allowed' if good else 'refused'}", (g, d),
                    xytext=offset, textcoords="offset points",
                    color=OK_COLOR if good else NO_COLOR, fontsize=9)

    ax.set_xlabel("target gamma [deg]")
    ax.set_ylabel("target delta [deg]")
    ax.set_title("Remote mode: targets allowed from the start of a recorded "
                 "corridor (shaded)", color=TEXT_COLOR, fontsize=11, loc="left")
    ax.grid(color=GRID_COLOR, lw=0.6)
    ax.set_xlim(gammas[0], gammas[-1])
    ax.set_ylim(deltas[0], deltas[-1])
    ax.legend(loc="lower right", frameon=False)
    fig.tight_layout()
    fig.savefig(OUT / "robot_safety_corridor.svg")
    plt.close(fig)


def zoom_figure(robot, path):
    start = path[0]
    centre = path[len(path) // 2]
    # Computed wider than shown, so the shading is not cut at the plot edge.
    gammas = np.arange(centre[1] - 5, centre[1] + 5.001, 0.02)
    deltas = np.arange(centre[2] - 3, centre[2] + 3.001, 0.02)
    ok = np.array([[allowed(robot, start, [start[0], g, d, 0, 0, 0])
                    for g in gammas] for d in deltas])

    fig, ax = plt.subplots(figsize=(8.2, 3.6), dpi=100)
    ax.contourf(gammas, deltas, ok.astype(float), levels=[0.5, 1.5],
                colors=[OK_COLOR], alpha=0.35)
    near = ((np.abs(path[:, 1] - centre[1]) < 4.5)
            & (np.abs(path[:, 2] - centre[2]) < 3))
    ax.plot(path[near, 1], path[near, 2], "o-", color=PATH_COLOR, ms=3, lw=1,
            label="recorded samples")
    for g, d in path[near][::3, 1:3]:
        ax.add_patch(plt.Rectangle((g - 1, d - 1), 2, 2, fill=False,
                                   ec=PATH_COLOR, lw=0.5, ls=":"))
    ax.set_xlim(centre[1] - 3, centre[1] + 3)
    ax.set_ylim(centre[2] - 2, centre[2] + 2)
    ax.set_xlabel("target gamma [deg]")
    ax.set_ylabel("target delta [deg]")
    ax.set_title("Close up: a target is allowed within +-1 deg in gamma and "
                 "delta of some recorded sample\n(dotted: the box around every "
                 "3rd sample; r is compared too, +-50 mm)",
                 color=TEXT_COLOR, fontsize=10, loc="left")
    ax.grid(color=GRID_COLOR, lw=0.6)
    ax.legend(loc="lower right", frameon=False)
    fig.tight_layout()
    fig.savefig(OUT / "robot_safety_zoom.svg")
    plt.close(fig)


def main():
    logging.basicConfig(level=logging.ERROR)
    robot, path = recorded_robot()
    corridor_figure(robot, path)
    zoom_figure(robot, path)
    print("wrote", OUT / "robot_safety_corridor.svg", "and",
          OUT / "robot_safety_zoom.svg")


if __name__ == "__main__":
    main()
