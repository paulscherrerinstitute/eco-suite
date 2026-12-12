"""Spherical <-> cartesian conversion for the Bernina detector arm.

The detector sits on the robot flange and must always point back at the sample,
so a "spherical" move is not just a coordinate change: the tool orientation
(rx, ry, rz) is a *function* of the direction (gamma, delta). These two
functions carry that convention, including the branch corrections that were
added one commit at a time in the pshell version ("Fixed error in sph2cart for
gamma > 180", "Fixed issue with delta, gamma > 90", "Fixed problems with
gamma < -90 and numerical issues when delta --> 90").

Convention, in the active frame (typically ``f_4mRad``):

* ``r``      -- sample-to-detector distance [mm]
* ``gamma``  -- horizontal scattering angle [deg], in the x/z plane
* ``delta``  -- vertical scattering angle [deg], out of that plane

    x = r cos(delta) sin(gamma)
    y = r sin(delta)
    z = r cos(delta) cos(gamma)

The orientation that convention gives is "the tool +z axis along the outward
radius, the tool x axis horizontal". ``rx_det``/``ry_det``/``rz_det`` add a
detector rotation on top of it: a rotation about the *tool's own* x, y and z
axes, about the tool point (the pivot does not move). In matrix form, with
``R(rx, ry, rz) = Rx(rx) Ry(ry) Rz(rz)`` (the Staeubli convention)::

    R_tool = R_pointing(gamma, delta) . R(rx_det, ry_det, rz_det)

All three zero is exactly the original convention.

The pshell original computed these inline in ``RobotBernina``; they are pure
functions of their arguments, so they live here where they can be tested
against the controller's own ``jointToPoint`` without a robot attached.
"""

from __future__ import annotations

import math

__all__ = ["deg2rad", "rad2deg", "sph2cart", "cart2sph", "clamp_unit",
           "DET_AXES", "rotation_matrix", "matrix_to_angles", "wrap_angle"]

#: The detector rotations on top of the pointing orientation [deg].
DET_AXES = ("rx_det", "ry_det", "rz_det")

#: Half-width of the "delta is effectively 90 deg" band, in degrees. Inside it
#: the rz formula below is numerically meaningless (see sph2cart).
DELTA_POLE_BAND = 0.05


def clamp_unit(value: float) -> float:
    """Clamp to [-1, 1] for asin/acos.

    Round-off in the products below routinely pushes the argument to
    1.0000000000000002, which is a hard ``ValueError: math domain error`` in
    Python. The pshell version had no guard and simply raised from inside the
    poll loop.
    """
    return max(-1.0, min(1.0, value))


def wrap_angle(value: float) -> float:
    """An angle difference brought into [-180, 180) [deg]."""
    return (value + 180.0) % 360.0 - 180.0


def rotation_matrix(rx, ry, rz):
    """3x3 rotation of a Staeubli trsf: Rx(rx) . Ry(ry) . Rz(rz) [deg]."""
    a, b, c = deg2rad([float(rx), float(ry), float(rz)])
    ca, sa, cb, sb, cc, sc = (math.cos(a), math.sin(a), math.cos(b),
                              math.sin(b), math.cos(c), math.sin(c))
    return [
        [cb * cc, -cb * sc, sb],
        [ca * sc + sa * sb * cc, ca * cc - sa * sb * sc, -sa * cb],
        [sa * sc - ca * sb * cc, sa * cc + ca * sb * sc, ca * cb],
    ]


def matrix_to_angles(m):
    """Inverse of :func:`rotation_matrix`: (rx, ry, rz) [deg], ry in [-90, 90].

    At ry = +-90 (gimbal lock) rx and rz are one rotation; rz is then 0.
    """
    ry = math.asin(clamp_unit(m[0][2]))
    if abs(m[0][2]) < 1.0 - 1e-12:
        rx = math.atan2(-m[1][2], m[2][2])
        rz = math.atan2(-m[0][1], m[0][0])
    else:
        rx = math.atan2(m[2][1], m[1][1])
        rz = 0.0
    return rad2deg([rx, ry, rz])


def _matmul(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)]
            for i in range(3)]


def _transpose(a):
    return [[a[j][i] for j in range(3)] for i in range(3)]


def deg2rad(angles):
    if hasattr(angles, "__len__"):
        return [a / 180.0 * math.pi for a in angles]
    return angles / 180.0 * math.pi


def rad2deg(angles):
    if hasattr(angles, "__len__"):
        return [a * 180.0 / math.pi for a in angles]
    return angles * 180.0 / math.pi


def sph2cart(r=None, gamma=None, delta=None, return_dict=True,
             rx_det=0.0, ry_det=0.0, rz_det=0.0, **kwargs):
    """(r, gamma, delta[, rx_det, ry_det, rz_det]) -> (x, y, z, rx, ry, rz).

    Units mm and deg. Orientation is derived so the tool z-axis stays aimed
    away from the origin, then rotated by ``rx_det``/``ry_det``/``rz_det``
    about the tool's own axes (see the module docstring). ``kwargs`` is
    accepted and ignored so a full cartesian/spherical dict can be splatted
    in directly, as the original did; ``None`` for a detector rotation counts
    as 0.
    """
    g_deg, d_deg = float(gamma), float(delta)
    g, d = deg2rad([g_deg, d_deg])

    x = r * math.cos(d) * math.sin(g)
    y = r * math.sin(d)
    z = r * math.cos(d) * math.cos(g)

    ry = -math.asin(clamp_unit(-math.cos(d) * math.sin(g)))
    cos_ry = math.cos(ry)
    if cos_ry == 0.0:
        rx = -math.pi / 2
    else:
        rx = -math.acos(clamp_unit(math.cos(d) * math.cos(g) / cos_ry))
    denom = math.cos(rx) ** 2 + (math.sin(ry) * math.sin(rx)) ** 2
    if denom == 0.0:
        rz = 0.0
    else:
        rz = math.asin(
            clamp_unit(-math.sin(ry) * math.sin(rx) * math.sqrt(1.0 / denom))
        )
    rx, ry, rz = rad2deg([rx, ry, rz])

    # Keep the detector orientation continuous across the +-90 deg branches
    # instead of flipping the detector over. Order matters: each correction
    # below assumes the previous ones have been applied.
    if g_deg > 90:
        rz = 180 - rz
    if g_deg < -90:
        rz = -180 - rz
    if d_deg > 90:
        rz = -rz
    # As delta -> 90 the arm points straight up, gamma and rz become the same
    # rotation, and the rz formula above degenerates (0/0). Snap to the limit.
    if 90 - DELTA_POLE_BAND < d_deg < 90 + DELTA_POLE_BAND:
        rz = g_deg
    if abs(rz // 180) > 0:
        rz = rz - (rz + 180) // 360 * 360
    rx = math.copysign(1, d_deg) * rx
    rz = math.copysign(1, d_deg) * rz

    det = [0.0 if v is None else float(v) for v in (rx_det, ry_det, rz_det)]
    if any(det):
        rx, ry, rz = matrix_to_angles(
            _matmul(rotation_matrix(rx, ry, rz), rotation_matrix(*det)))

    if return_dict:
        return {"x": x, "y": y, "z": z, "rx": rx, "ry": ry, "rz": rz}
    return [x, y, z, rx, ry, rz]


def cart2sph(x=None, y=None, z=None, return_dict=True, ry_fallback=None,
             with_det=False, **kwargs):
    """(x, y, z) [mm] -> (r, gamma, delta) [mm, deg].

    On the y-axis (x == z == 0) gamma is undefined; the original fell back to
    the current ``ry`` readback, so ``ry_fallback`` (or ``ry`` in ``kwargs``)
    supplies it. Without ``with_det`` orientation inputs are otherwise ignored
    -- r/gamma/delta only need the position.

    With ``with_det=True`` the result also has ``rx_det``/``ry_det``/``rz_det``:
    the rotation of the pose's orientation (``rx``/``ry``/``rz`` in
    ``kwargs``, required) relative to the pointing orientation at that
    gamma/delta, so that ``sph2cart(**cart2sph(**pose, with_det=True))``
    reproduces the pose.
    """
    x, y, z = float(x), float(y), float(z)
    r = math.sqrt(x * x + y * y + z * z)
    if z * z + x * x > 0:
        gamma = math.copysign(1, x) * math.acos(
            clamp_unit(z / math.sqrt(z * z + x * x))
        )
    else:
        fallback = kwargs.get("ry", ry_fallback)
        if fallback is None:
            raise ValueError(
                "gamma is undefined at x == z == 0; pass ry_fallback=<current ry>"
            )
        gamma = deg2rad(float(fallback))
    delta = 0.0 if r == 0 else math.asin(clamp_unit(y / r))
    gamma, delta = rad2deg([gamma, delta])
    result = {"r": r, "gamma": gamma, "delta": delta}
    if with_det:
        result.update(det_from_pose(gamma, delta, kwargs["rx"], kwargs["ry"],
                                    kwargs["rz"]))
    if return_dict:
        return result
    return list(result.values())


def det_from_pose(gamma, delta, rx, ry, rz):
    """``rx_det``/``ry_det``/``rz_det`` of tool orientation (rx, ry, rz) at
    the direction (gamma, delta): ``R_pointing^T . R_tool``, as angles.

    Values within 1e-9 deg of zero are returned as 0.0, so a pose produced
    by plain ``sph2cart`` reads back as exactly no detector rotation.
    """
    pointing = sph2cart(r=1.0, gamma=gamma, delta=delta)
    relative = _matmul(_transpose(rotation_matrix(pointing["rx"],
                                                  pointing["ry"],
                                                  pointing["rz"])),
                       rotation_matrix(rx, ry, rz))
    angles = [0.0 if abs(a) < 1e-9 else a for a in matrix_to_angles(relative)]
    return dict(zip(DET_AXES, angles))
