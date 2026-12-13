"""Refining the detector tool from the attenuated direct beam on the detector.

The robot rotates and places the detector about its *tool point* (tool
coordinates = where that point and its axes are on the flange). Where the
tool axis really pierces the sensor, and how far the sensor plane is from
the tool point, follow from the position of the direct-beam spot (in pixels)
while the robot moves in a few well-chosen ways:

=====================  ====================================================
measurement            what it gives
=====================  ====================================================
gamma = delta = 0      the spot S0 -- jfview's geometry ``center`` (where the
                       arm points with all detector angles 0)
small gamma, delta     how the pixel axes lie relative to tool x/y (rotation,
steps                  mirroring), and the sample-sensor distance D:
                       the spot moves by D * tan(step)
rz_det scan            the spot circles around the pixel C where the tool
                       axis pierces the sensor. At gamma = delta = 0 the
                       beam runs along the tool axis, so do it with a small
                       gamma or delta offset (1-2 deg) for a real circle.
rx_det or ry_det scan  h, the distance of the sensor plane from the tool
                       point along tool z: rotating about tool x by a, the
                       spot moves along tool y as b/cos(a) + h*tan(a)
                       (about tool y: b/cos(a) - h*tan(a)). h is first
                       order in a: a few degrees each way suffice.
=====================  ====================================================

Result: tool x/y such that the tool axis pierces the sensor at a chosen
reference pixel (C -> reference), tool z such that the tool point lies on
the sensor plane (h -> 0), and as cross-checks D against t_det + h and S0
against C (the beam passing off the frame axis is a frame, not a tool,
error).

Coordinates: tool-plane (x, y) in mm on the sensor plane, measured from the
tool axis; pixels (col, row) of the geometry-corrected image (jf.live), 0.075
mm. ``M`` maps tool-plane mm to pixels: p = C + M u.
"""

from __future__ import annotations

import math

import numpy as np

from .arm_model import matrix_to_trsf, trsf_to_matrix

PIXEL_MM = 0.075


# ------------------------------------------------------------- the spot

def find_spot(image, window=12, threshold=0.2):
    """Centroid of the brightest spot (the attenuated direct beam).

    Background = median of the image; the maximum of a 3x3-smoothed copy
    gives the spot, then an intensity-weighted centroid over a +-`window`
    pixel box of the pixels above `threshold` x the peak. NaN pixels (gaps,
    masked) are ignored. Returns {"col", "row", "peak", "sigma", "n"}.
    """
    img = np.asarray(image, dtype=float)
    finite = np.isfinite(img)
    work = np.where(finite, img, np.nan)
    background = float(np.nanmedian(work))
    work = np.nan_to_num(work - background, nan=0.0)
    smooth = work.copy()
    smooth[1:-1, 1:-1] = sum(work[1 + dy:work.shape[0] - 1 + dy,
                                  1 + dx:work.shape[1] - 1 + dx]
                             for dy in (-1, 0, 1) for dx in (-1, 0, 1)) / 9.0
    r0, c0 = np.unravel_index(int(np.argmax(smooth)), smooth.shape)
    rs = slice(max(r0 - window, 0), r0 + window + 1)
    cs = slice(max(c0 - window, 0), c0 + window + 1)
    box = work[rs, cs]
    peak = float(box.max())
    w = np.where(box > threshold * peak, box, 0.0)
    rows, cols = np.mgrid[rs, cs]
    total = w.sum()
    if total <= 0:
        raise ValueError("no spot found")
    col = float((w * cols).sum() / total)
    row = float((w * rows).sum() / total)
    sigma = float(math.sqrt(max((w * ((cols - col) ** 2 + (rows - row) ** 2)).sum()
                                / total / 2.0, 0.0)))
    return {"col": col, "row": row, "peak": peak, "sigma": sigma,
            "n": int((w > 0).sum())}


# ------------------------------------------------------------------ fits

def fit_axes(steps, pixel_mm=PIXEL_MM):
    """Pixel axes and sample-sensor distance from small gamma/delta steps
    at gamma = delta = 0.

    `steps`: list of (dgamma_deg, ddelta_deg, (dcol, drow)) -- the spot's
    shift for that step. A gamma step moves the spot by -D*tan(dgamma)
    along tool x, a delta step by -D*tan(ddelta) along tool y. Returns
    {"M": 2x2 (pixels per tool-plane mm), "D": mm, "mirrored": bool,
    "angle_deg": rotation of the pixel axes against tool x/y, "residual_px"}.
    """
    T = np.array([[math.tan(math.radians(g)), math.tan(math.radians(d))]
                  for g, d, _ in steps])
    P = np.array([s[2] for s in steps], dtype=float) * pixel_mm   # mm on the sensor
    # P = -D * T @ A.T with A = R(phi) diag(1, s): fit L = -D A, then split.
    L, *_ = np.linalg.lstsq(T, P, rcond=None)
    L = L.T
    U, S, Vt = np.linalg.svd(-L)
    D = float(S.mean())
    A = U @ Vt                                                   # nearest orthogonal
    mirrored = bool(np.linalg.det(A) < 0)
    angle = math.degrees(math.atan2(A[1, 0], A[0, 0]))
    resid = P - (-D * T @ A.T)
    return {"M": A / pixel_mm, "D": D, "mirrored": mirrored, "angle_deg": angle,
            "residual_px": float(np.abs(resid).max() / pixel_mm) if len(P) else 0.0}


def _rot2(theta_deg):
    t = math.radians(theta_deg)
    return np.array([[math.cos(t), -math.sin(t)], [math.sin(t), math.cos(t)]])


def fit_rotation_center(angles, pixels, mirrored=None):
    """Pixel C where the tool axis pierces the sensor, from the spot under
    rz_det rotations: rotating the detector by +a about tool z turns the
    spot by -a about C in tool-plane coordinates (by +a in pixels if the
    pixel axes are mirrored). With `mirrored` None both are tried.
    Returns {"center": (col, row), "radius_px", "mirrored", "residual_px"}.
    """
    angles = np.asarray(angles, float)
    P = np.asarray(pixels, float)
    best = None
    for m in ([mirrored] if mirrored is not None else [False, True]):
        sign = 1.0 if m else -1.0
        # p_i = C + R(sign*a_i) v : linear in (C, v)
        rows, rhs = [], []
        for a, p in zip(angles, P):
            R = _rot2(sign * a)
            rows.append(np.hstack([np.eye(2), R]))
            rhs.append(p)
        A = np.vstack(rows)
        b = np.concatenate(rhs)
        x, *_ = np.linalg.lstsq(A, b, rcond=None)
        resid = float(np.abs(A @ x - b).max())
        if best is None or resid < best["residual_px"]:
            best = {"center": (float(x[0]), float(x[1])),
                    "radius_px": float(np.hypot(x[2], x[3])),
                    "mirrored": m, "residual_px": resid}
    return best


def fit_tilt(axis, angles, pixels, center, M):
    """h (mm, sensor plane at z = h in tool coordinates) from the spot under
    rx_det (axis "rx_det") or ry_det rotations through the tool point.
    Returns {"h", "b", "residual_mm"}."""
    a = np.radians(np.asarray(angles, float))
    U = (np.linalg.inv(M) @ (np.asarray(pixels, float) - np.asarray(center)).T).T
    if axis == "rx_det":
        y = U[:, 1]
        A = np.column_stack([1 / np.cos(a), np.tan(a)])
        (b, h), *_ = np.linalg.lstsq(A, y, rcond=None)
        resid = y - A @ [b, h]
    elif axis == "ry_det":
        x = U[:, 0]
        A = np.column_stack([1 / np.cos(a), -np.tan(a)])
        (b, h), *_ = np.linalg.lstsq(A, x, rcond=None)
        resid = x - A @ [b, h]
    else:
        raise ValueError("axis must be 'rx_det' or 'ry_det'")
    return {"h": float(h), "b": float(b), "residual_mm": float(np.abs(resid).max())}


def corrected_tool(tool_trsf, center, reference, M, h=0.0):
    """New tool coordinates: the tool point moved within the tool's own
    axes so that the tool axis pierces the sensor at `reference` (pixel)
    instead of `center`, and onto the sensor plane (by h along tool z).
    Returns (new trsf, shift (dx, dy, dz) in tool axes, mm)."""
    u = np.linalg.inv(M) @ (np.asarray(reference, float) - np.asarray(center, float))
    shift = np.array([u[0], u[1], h])
    T = trsf_to_matrix(tool_trsf)
    T[:3, 3] = T[:3, 3] + T[:3, :3] @ shift
    return [round(v, 3) for v in matrix_to_trsf(T)], shift


# --------------------------------------------------- simulated detector

class SimulatedDetector:
    """The spot a direct beam (along frame z, through `beam_offset` mm in
    frame x/y) makes on a sensor whose plane is at z = `h` in tool
    coordinates and whose tool axis pierces it at pixel `axis_pixel`, for a
    robot pose in spherical coordinates. For tests and dry runs."""

    def __init__(self, h=0.0, axis_pixel=(520.0, 260.0), angle_deg=0.0,
                 mirrored=False, beam_offset=(0.0, 0.0), pixel_mm=PIXEL_MM):
        self.h = h
        self.axis_pixel = np.asarray(axis_pixel, float)
        A = _rot2(angle_deg) @ np.diag([1.0, -1.0 if mirrored else 1.0])
        self.M = A / pixel_mm
        self.beam_offset = beam_offset

    def spot(self, r, gamma=0.0, delta=0.0, rx_det=0.0, ry_det=0.0, rz_det=0.0):
        from .kinematics import sph2cart
        c = sph2cart(r=r, gamma=gamma, delta=delta, rx_det=rx_det, ry_det=ry_det,
                     rz_det=rz_det, return_dict=True)
        T = trsf_to_matrix([c[k] for k in ("x", "y", "z", "rx", "ry", "rz")])
        Tinv = np.linalg.inv(T)
        o = Tinv @ np.array([self.beam_offset[0], self.beam_offset[1], 0.0, 1.0])
        d = Tinv[:3, :3] @ np.array([0.0, 0.0, 1.0])
        t = (self.h - o[2]) / d[2]
        u = o[:2] + t * d[:2]
        return self.axis_pixel + self.M @ u

    def image(self, shape=(514, 1030), sigma=2.0, peak=1000.0, **pose):
        col, row = self.spot(**pose)
        rr, cc = np.indices(shape, dtype=float)
        return peak * np.exp(-((cc - col) ** 2 + (rr - row) ** 2) / (2 * sigma ** 2)) + 5.0


# ------------------------------------------------- guided measurement

class ToolCalibration:
    """Step by step, against the robot (``rob``) and a JUNGFRAU live stream
    (``jf.live``, or anything with ``image(n)``). Every step moves the robot
    with rob.move (remote safety, preview and power handling apply) and goes
    back to where it started. Nothing is applied: :meth:`result` proposes
    the tool coordinates, ``rob.config.tool_coordinates(...)`` sets them.

        tc = rob.tool_calibration(jf.live)   # at gamma=delta=0, attenuated beam
        tc.measure_zero()
        tc.gamma_delta_steps(step=1.0)
        tc.rz_scan([-30, -15, 0, 15, 30], gamma=1.5)
        tc.tilt_scan("rx_det", [-8, -4, 0, 4, 8])     # or "ry_det"
        tc.result(reference=(515, 257))              # pixel for the tool axis
    """

    def __init__(self, robot, live, frames=20, window=12):
        self.robot = robot
        self.live = live
        self.frames = frames
        self.window = window
        self.measurements = []
        self.zero = None
        self.axes = None
        self.rotation = None
        self.tilt = None

    # -- primitives
    def _pose(self):
        return {k: self.robot.spherical.__dict__[k].get_current_value()
                for k in ("t_det", "gamma", "delta", "rx_det", "ry_det", "rz_det")}

    def spot(self):
        s = find_spot(self.live.image(self.frames), window=self.window)
        return np.array([s["col"], s["row"]]), s

    def _measure_at(self, **pose):
        self.robot.move(**pose)
        p, info = self.spot()
        self.measurements.append({"pose": self._pose(), "spot": p.tolist(), **info})
        return p

    def _restore(self, start):
        self.robot.move(**{k: start[k] for k in ("gamma", "delta", "rx_det",
                                                 "ry_det", "rz_det")})

    # -- steps
    def measure_zero(self):
        """Spot at the current pose (meant: gamma = delta = 0, rotations 0)."""
        p, info = self.spot()
        self.zero = {"pose": self._pose(), "spot": p, **info}
        print(f"S0 = ({p[0]:.2f}, {p[1]:.2f}) px, peak {info['peak']:.0f}, "
              f"sigma {info['sigma']:.1f} px")
        return p

    def gamma_delta_steps(self, step=1.0):
        start = self._pose()
        p0, _ = self.spot()
        steps = []
        try:
            for dg, dd in ((step, 0.0), (-step, 0.0), (0.0, step), (0.0, -step)):
                p = self._measure_at(gamma=start["gamma"] + dg, delta=start["delta"] + dd)
                steps.append((dg, dd, tuple(p - p0)))
        finally:
            self._restore(start)
        self.axes = fit_axes(steps)
        a = self.axes
        print(f"pixel axes rotated {a['angle_deg']:.2f} deg against tool x/y"
              f"{', mirrored' if a['mirrored'] else ''}; sample-sensor distance "
              f"D = {a['D']:.1f} mm (t_det {start['t_det']:.1f}); fit residual "
              f"{a['residual_px']:.2f} px")
        return self.axes

    def rz_scan(self, angles=(-30, -15, 0, 15, 30), gamma=1.5, delta=0.0):
        start = self._pose()
        pts = []
        try:
            for a in angles:
                pts.append(self._measure_at(gamma=start["gamma"] + gamma,
                                            delta=start["delta"] + delta,
                                            rz_det=start["rz_det"] + a))
        finally:
            self._restore(start)
        mirrored = self.axes["mirrored"] if self.axes else None
        self.rotation = fit_rotation_center(angles, pts, mirrored)
        c = self.rotation["center"]
        print(f"tool axis pierces the sensor at C = ({c[0]:.2f}, {c[1]:.2f}) px; "
              f"circle radius {self.rotation['radius_px']:.1f} px, residual "
              f"{self.rotation['residual_px']:.2f} px")
        return self.rotation

    def tilt_scan(self, axis="rx_det", angles=(-8, -4, 0, 4, 8)):
        if self.axes is None or self.rotation is None:
            raise RuntimeError("run gamma_delta_steps() and rz_scan() first")
        start = self._pose()
        pts = []
        try:
            for a in angles:
                pts.append(self._measure_at(**{axis: start[axis] + a}))
        finally:
            self._restore(start)
        self.tilt = fit_tilt(axis, angles, pts, self.rotation["center"], self.axes["M"])
        print(f"sensor plane {self.tilt['h']:+.2f} mm from the tool point along "
              f"tool z; residual {self.tilt['residual_mm']:.3f} mm")
        return self.tilt

    def result(self, reference=None):
        """Proposed tool coordinates (not applied). `reference`: the pixel
        the tool axis should pierce; default: keep x/y (only z changes)."""
        tool = self.robot.config.tool_coordinates()
        if self.rotation is None or self.axes is None:
            raise RuntimeError("run gamma_delta_steps() and rz_scan() first")
        c = self.rotation["center"]
        h = self.tilt["h"] if self.tilt else 0.0
        new, shift = corrected_tool(tool, c, reference if reference is not None else c,
                                    self.axes["M"], h)
        out = {"tool_coordinates": tool, "proposed": new,
               "shift_tool_axes_mm": shift.tolist(),
               "jfview_center": None, "jfview_distance": None}
        lines = [f"current tool  {tool}", f"proposed tool {new}",
                 f"  shift in tool axes: x {shift[0]:+.2f}  y {shift[1]:+.2f}  "
                 f"z {shift[2]:+.2f} mm"]
        if self.zero is not None:
            s0 = self.zero["spot"]
            off = np.linalg.inv(self.axes["M"]) @ (np.asarray(s0) - np.asarray(c))
            out["jfview_center"] = (float(s0[0]), float(s0[1]))
            lines.append(f"  beam at zero angles S0 = ({s0[0]:.1f}, {s0[1]:.1f}) px, "
                         f"{np.hypot(*off):.2f} mm from the tool axis "
                         "(beam off the frame axis: a frame, not a tool, matter)")
        D = self.axes["D"]
        out["jfview_distance"] = D
        lines.append(f"  sample-sensor distance D = {D:.1f} mm"
                     + (f"; t_det + h = {self._pose()['t_det'] + h:.1f} mm"
                        if self.tilt else ""))
        lines.append("  jfview: jf.live.set_geometry(center=S0, distance=D)")
        print("\n".join(lines))
        return out
