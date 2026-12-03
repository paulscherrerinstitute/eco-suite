"""Correction algorithms of a matrix feedback loop, simple to involved.

A :class:`~eco.feedback.core.MatrixFeedbackLoop` corrects N detectors with M
actuators through a measured response matrix R (``R[i, j]`` =
d detector_i / d actuator_j). Every cycle it computes an actuator step
``du`` from the error ``e = reference - readings`` and adds it to the
actuators, so all variants below act as integral control: an error left over
is corrected again next cycle until it is gone.

The options, in the order to try them (``ALGORITHMS``, shown the same way in
the panels and in ``fb.service.algorithms()``):

1. ``pid``: not a matrix loop -- one detector, one actuator
   (:class:`~eco.feedback.core.FeedbackLoop`). Simplest, enough when the axes
   do not influence each other.
2. ``svd``: ``du = gain * pinv(W R) W e``, singular values below
   ``rcond * s_max`` dropped. One number to tune. The default.
3. ``modal``: the same inverse, but each singular mode filtered softly
   (Tikhonov, ``tikhonov`` relative to ``s_max``) instead of cut off, and each
   mode with its own gain factor (``mode_gains``). Weak, noisy directions
   then get a low gain while stiff ones stay fast.
4. ``filter="average"``: the readings smoothed (exponential average,
   ``filter_alpha``) before the error is formed. Works with 2, 3 and 6.
5. ``filter="kalman"``: the readings estimated from a model -- they drift
   (``kalman_drift``, per sqrt(second)) and are noisy (``kalman_noise``) --
   and from the moves the loop made itself (``R du``), so smoothing does not
   lag behind the loop's own corrections. With integral control this is the
   LQG controller for a drifting, static system.
6. ``constrained``: ``du`` from a bounded least-squares problem: the
   actuator limits (``out_min``/``out_max``) and a largest step per cycle
   (``max_step``) are part of the solution. Clipping each actuator after
   the inverse (2, 3) bends the correction when one of them saturates, and
   the others then push the coupled detectors the wrong way; here the best
   correction within the limits is found. This is model-predictive control
   with a one-cycle horizon -- for a system without dynamics of its own,
   a longer horizon adds nothing.
7. ``feedforward``: a function (Python API) giving actuator offsets from a
   known cause -- photon energy, a gap, a temperature; its change is applied
   directly each cycle and the feedback only trims. Corrects predictable
   shifts without lag, e.g. during an energy scan.
8. ``adapt_matrix``: R learned while the loop runs (recursive least squares
   with forgetting, ``adapt_rate`` <= 0.05: each cycle's move and the
   detectors' change refine R), for a response that changes with energy or
   focusing. Learns only from moves that stand out of the noise, ignores
   jumps a move does not explain, stays within 50 % of the measured matrix,
   and a watchdog goes back to the measured matrix (``reset_matrix``) and
   stops adapting when the error keeps growing.

Not here, on purpose: a horizon MPC (see 6), and model-free optimisation
(extremum seeking, Bayesian optimisation) -- that maximises a signal rather
than holding readings at a reference; eco has it in ``eco.acquisition``'s
adaptive scans and optimize.
"""

from __future__ import annotations

import math

import numpy as np

#: (name, title, one-line description), simple to involved. "pid" is the
#: single-axis loop, the rest are settings of a matrix loop.
ALGORITHMS = [
    ("pid", "PID (one axis)",
     "one detector, one actuator; enough when the axes do not influence each other"),
    ("svd", "SVD, one gain",
     "matrix loop: pseudo-inverse of the response matrix, small singular values cut off (rcond)"),
    ("modal", "SVD, per mode",
     "soft cutoff (tikhonov) and a gain factor per singular mode (mode_gains)"),
    ("average", "+ averaging filter",
     "readings smoothed before the error is formed (filter='average', filter_alpha)"),
    ("kalman", "+ Kalman filter",
     "readings estimated from drift and noise and the loop's own moves "
     "(filter='kalman', kalman_noise, kalman_drift)"),
    ("constrained", "constrained step",
     "limits (out_min/out_max) and max_step part of the solution, so the axes stay decoupled"),
    ("feedforward", "+ feedforward",
     "known causes (energy, gap, ...) applied directly, the feedback trims (Python API)"),
    ("adaptive", "+ adaptive matrix",
     "response matrix corrected while running (adapt_matrix, adapt_rate)"),
]

#: values of MatrixFeedbackLoop.algorithm
MATRIX_ALGORITHMS = ("svd", "modal", "constrained")
#: values of MatrixFeedbackLoop.filter
FILTERS = (None, "average", "kalman")


def algorithms() -> list[dict]:
    return [{"name": n, "title": t, "description": d} for n, t, d in ALGORITHMS]


# -- the step du ----------------------------------------------------------------


def svd_step(R, error, weights, gain, rcond):
    """``gain * pinv(W R, rcond) W e`` -- the classic orbit-feedback step."""
    Rw = R * weights[:, None]
    return gain * (np.linalg.pinv(Rw, rcond=rcond) @ (error * weights))


def modal_filter_factors(s, rcond, tikhonov, mode_gains=None):
    """Per singular value s_i the factor replacing 1/s_i: soft (Tikhonov)
    ``s_i / (s_i^2 + (tikhonov*s_max)^2)``, zero below ``rcond*s_max``, times
    the mode's gain factor."""
    s = np.asarray(s, dtype=float)
    if s.size == 0:
        return s
    smax = s[0]
    lam = tikhonov * smax
    with np.errstate(divide="ignore", invalid="ignore"):
        f = np.where(s > rcond * smax, s / (s * s + lam * lam), 0.0)
    f = np.nan_to_num(f)
    if mode_gains is not None:
        g = np.ones_like(s)
        given = np.asarray(list(mode_gains)[: s.size], dtype=float)
        g[: given.size] = given
        f = f * g
    return f


def modal_step(R, error, weights, gain, rcond, tikhonov, mode_gains=None):
    """The step through each singular mode separately (see module doc, 3)."""
    Rw = R * weights[:, None]
    U, s, Vt = np.linalg.svd(Rw, full_matrices=False)
    f = modal_filter_factors(s, rcond, tikhonov, mode_gains)
    return gain * (Vt.T @ (f * (U.T @ (error * weights))))


def constrained_step(R, error, weights, gain, tikhonov, current, lo, hi, max_step):
    """The step minimising ``|W (R du - gain e)|^2 + (tikhonov s_max)^2 |du|^2``
    with ``lo <= current + du <= hi`` and ``|du| <= max_step`` (each per
    actuator, ``None`` for no bound). Returns (du, which actuators sit at
    their position limit)."""
    from scipy.optimize import lsq_linear

    Rw = R * weights[:, None]
    m = R.shape[1]
    smax = np.linalg.norm(Rw, 2) if Rw.size else 1.0
    # a trace of regularisation keeps a rank-deficient problem unique
    lam = max(tikhonov, 1e-9) * (smax or 1.0)
    A = np.vstack([Rw, lam * np.eye(m)])
    b = np.concatenate([gain * error * weights, np.zeros(m)])

    lb = np.full(m, -np.inf)
    ub = np.full(m, np.inf)
    for j in range(m):
        if lo[j] is not None:
            lb[j] = max(lb[j], lo[j] - current[j])
        if hi[j] is not None:
            ub[j] = min(ub[j], hi[j] - current[j])
        if max_step[j] is not None:
            lb[j] = max(lb[j], -abs(max_step[j]))
            ub[j] = min(ub[j], abs(max_step[j]))
        if lb[j] > ub[j]:
            # outside its limits by more than one step: back towards them,
            # as far as max_step allows
            back = (hi[j] - current[j]) if hi[j] is not None and current[j] > hi[j] \
                else (lo[j] - current[j])
            ms = abs(max_step[j]) if max_step[j] is not None else abs(back)
            lb[j] = ub[j] = float(np.clip(back, -ms, ms))
    if np.all(lb == ub):
        du = lb.copy()
    else:
        free = lb < ub
        du = lb.copy()
        sol = lsq_linear(A[:, free], b - A[:, ~free] @ lb[~free],
                         bounds=(lb[free], ub[free]), method="bvls")
        du[free] = sol.x
    at_limit = []
    for j in range(m):
        tol = 1e-9 * max(1.0, abs(current[j]))
        hit = ((hi[j] is not None and current[j] + du[j] >= hi[j] - tol)
               or (lo[j] is not None and current[j] + du[j] <= lo[j] + tol))
        at_limit.append(bool(hit))
    return du, at_limit


# -- reading filters --------------------------------------------------------------


class AverageFilter:
    """Exponential average of the readings, shifted by the change the loop's
    own moves cause (``predict``), so it smooths noise without lagging behind
    the corrections."""

    kind = "average"

    def __init__(self, alpha=0.3):
        self.alpha = float(alpha)
        self.estimate = None

    def predict(self, expected_change, dt):
        if self.estimate is not None:
            self.estimate = self.estimate + expected_change

    def update(self, readings, dt):
        y = np.asarray(readings, dtype=float)
        if self.estimate is None:
            self.estimate = y.copy()
        else:
            self.estimate = self.estimate + self.alpha * (y - self.estimate)
        return self.estimate


class KalmanFilter:
    """Each detector a random walk (``drift``, per sqrt(s)) read with white
    noise (``noise``); the loop's moves enter as known input (``predict``).
    Diagonal: one scalar filter per detector, the gain set by drift/noise.

    The loop calls ``predict`` (with the change its last move should cause,
    zero when it did not move) and then ``update`` every cycle."""

    kind = "kalman"

    def __init__(self, noise=0.01, drift=0.01):
        self.noise = noise
        self.drift = drift
        self.estimate = None
        self.variance = None

    @staticmethod
    def _vec(v, n):
        a = np.asarray(v, dtype=float)
        return np.full(n, float(a)) if a.ndim == 0 else a

    def predict(self, expected_change, dt):
        if self.estimate is None:
            return
        n = self.estimate.size
        self.estimate = self.estimate + expected_change
        self.variance = self.variance + self._vec(self.drift, n) ** 2 * max(dt, 0.0)

    def update(self, readings, dt):
        y = np.asarray(readings, dtype=float)
        r2 = self._vec(self.noise, y.size) ** 2
        if self.estimate is None:
            self.estimate, self.variance = y.copy(), r2.copy()
            return self.estimate
        k = self.variance / (self.variance + r2)
        self.estimate = self.estimate + k * (y - self.estimate)
        self.variance = (1 - k) * self.variance
        return self.estimate


def make_filter(kind, alpha=0.3, noise=0.01, drift=0.01):
    if kind in (None, "none", ""):
        return None
    if kind == "average":
        return AverageFilter(alpha)
    if kind == "kalman":
        return KalmanFilter(noise, drift)
    raise ValueError(f"filter must be one of {FILTERS}, not {kind!r}")


# -- response matrix estimate ----------------------------------------------------


class MatrixEstimator:
    """Recursive least squares with forgetting for R from the loop's moves:
    each informative cycle (move ``du``, detector change ``dy``) refines R
    in the direction moved, and unlike a Broyden update it keeps what
    earlier moves in other directions taught. ``rate`` is how quickly old
    information is forgotten (1 - forgetting factor): 0.02 keeps about the
    last 50 informative moves. The first move starts from the measured R
    (trusted like one move's worth of data)."""

    def __init__(self, rate=0.02, max_relative_change=0.2):
        self.rate = rate
        self.max_relative_change = max_relative_change
        self.P = None  # inverse information of the moves, m x m

    def update(self, R, du, dy):
        du = np.asarray(du, dtype=float)
        dy = np.asarray(dy, dtype=float)
        nn = float(du @ du)
        if nn == 0 or not math.isfinite(nn):
            return R
        m = du.size
        if self.P is None or self.P.shape != (m, m):
            self.P = np.eye(m) / nn
            self._cap = 10 * np.trace(self.P)
        lam = 1.0 - min(max(self.rate, 0.0), 0.05)  # see core.ADAPT_MAX_RATE
        Pu = self.P @ du
        k = Pu / (lam + du @ Pu)
        delta = np.outer(dy - R @ du, k)
        limit = self.max_relative_change * np.linalg.norm(R)
        size = np.linalg.norm(delta)
        if limit > 0 and size > limit:  # one cycle never changes R by much
            delta *= limit / size
        self.P = (self.P - np.outer(k, Pu)) / lam
        # forgetting must not let P grow while the moves teach little (it
        # would then fit noise): at most 10x the uncertainty of the start
        if np.trace(self.P) > self._cap:
            self.P *= self._cap / np.trace(self.P)
        return R + delta

    def reset(self):
        self.P = None
