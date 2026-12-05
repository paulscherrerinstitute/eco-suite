"""Optimizing scans: maximise a live signal over several adjustables while an
ordinary ``StepScan`` records every point.

User documentation: ``docs/optimize.md``. Entry point: ``Scans.optimize``.
The scan machinery is the adaptive scan's (``eco.acquisition.adaptive``):
``OptimizeDriver`` is an ``AdaptiveDriver`` whose strategy, ``Optimizer``,
places points anywhere (a mesh without a grid, kind "line"/"path"), not on a
candidate grid. ``Optimizer`` is pure numpy and knows nothing about eco
(``tests/test_optimize.py`` drives it with plain functions).

Coordinates: every axis is counted in its *step* from the start position,
``u = (x - start) / step``. The step is the operator's "a move that changes
the signal clearly near the optimum", so distances, curvatures and the
largest move mean the same for a mm stage, a rotation and a delay.

The algorithm, written as a generator (``Optimizer._algorithm``) that yields
batches of points and receives their values:

1. **Probe** around the centre: the centre `repeats` times (noise), +-1 step
   per axis and, with `pairs`, both diagonals of every axis pair. A local
   quadratic model ``f = a + g.du + du.H.du/2`` is fitted to the points near
   the centre (weighted least squares). The eigenvectors of ``H`` are the
   coupled *directions* ("x and rz together"), sorted by curvature.
2. **Calibrate followers** (``follow={axis: "calibrate"}``): once the model
   has a significant maximum along such an axis, its best value is an affine
   function of the others, ``u_D = c_D - H_DD^-1 (g_D + H_DF (u_F - c_F))``;
   from then on it is not searched but moved along with these coefficients
   (they are printed and stored in the scan). The directions are then those
   of the profile (the Schur complement of ``H_DD``).
3. **Line searches** along the directions (and first along the model's
   Newton step), RCDS-like (X. Huang, NIM A 726 (2013)): bracket the maximum
   with growing steps until the signal is clearly (3 sigma) worse than the
   best on the line, fill the bracket, fit a parabola. Cycles repeat while
   they improve by more than 2 sigma; the model and directions are refitted
   from all data near the new centre between cycles.
4. **Probe again** at the optimum: the final model, eigen-axes and, if not
   done yet, the calibration.
5. **Check** for a better maximum elsewhere: a Gaussian process through all
   points; points within the limits whose upper confidence bound (mean + 2
   sigma) exceeds the best clearly are measured. A better one restarts 1-4
   there.
6. **Best**: the best point is measured `repeats` times; the scan ends
   there.

Fixed followers (``follow={follower: {axis: coefficient}}``) are extra scan
adjustables that are never searched: ``follower = start + sum(coefficient *
(axis - axis_start))``.
"""

import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from eco.acquisition.adaptive import AdaptiveDriver

PROBE_RADIUS = 2.5  # steps: weight radius of the local quadratic fit
LINE_MAX_POINTS = 12  # points per line search
LINE_DROP = 0.1  # the first move of a line search: ~10 % change by the known curvature
STOP_GAIN = 0.005  # a cycle gaining less than this fraction of the signal ends
GOLD = 1.618
CHECK_CANDIDATES = 4000
SURPRISE = 0.5  # check point above the model's mean by 3 sigma + this x its sd: searched around
SUSPICIOUS_ERROR = 5.0  # a point's error this many times the typical one: measured again
CALIBRATION_OFFSET = 0.3  # steps: calibrate only this close to the calibrated axis' best


# --------------------------------------------------------------------------
# setup: axis specs and follow= into numbers


def _adjustable_limits(adj):
    try:
        low, high = adj.get_limits()
        low, high = float(low), float(high)
    except Exception:
        return -math.inf, math.inf
    if not (math.isfinite(low) or math.isfinite(high)) or low == high:
        return -math.inf, math.inf  # (0, 0) is "no limits" for motor records
    return low, high


def _name(adj):
    try:
        from eco.utilities.utilities import get_eco_name

        return get_eco_name(adj)
    except Exception:
        return getattr(adj, "name", None) or repr(adj)


def _match_name(name, names):
    """Index of `name` in `names`: the same name, else the only one that
    ends the same way ("x" for "xrd.thc.x", or a name stored under a
    shorter or longer path), else the only one with the same last part;
    None if there is no unique match."""
    names = [str(n) for n in names]
    name = str(name)
    if name in names:
        return names.index(name)
    hits = [k for k, other in enumerate(names) if other.endswith("." + name) or name.endswith("." + other)]
    if len(hits) != 1:
        last = name.split(".")[-1]
        hits = [k for k, other in enumerate(names) if other.split(".")[-1] == last]
    return hits[0] if len(hits) == 1 else None


def _match_key(name, mapping):
    """The key of `mapping` that `name` matches (see _match_name), or None."""
    keys = list(mapping)
    k = _match_name(name, keys)
    return None if k is None else keys[k]


PULSE_RATE = 100.0  # Hz: SwissFEL pulse ids count at 100 Hz


def step_response(samples, pulse_ids=None, y_before=None, rate=PULSE_RATE):
    """How the signal followed a move, from the shots of the point after it
    (recorded from the end of the move on): dead time and time constant of
    ``y = y_before`` until the dead time, then ``y_after + (y_before -
    y_after) exp(-(t - dead time) / tau)``, ``y_after`` from the last third.
    Times from the pulse ids (`rate` per second), else one shot per 1/rate.
    Returns dict(clear, dead_time, tau, settling_time = dead time + 3 tau,
    y_before, y_after, duration, n, note)."""
    y = np.asarray(samples, float)
    ok = np.isfinite(y)
    t = (np.asarray(pulse_ids, float) if pulse_ids is not None and len(pulse_ids) == len(y)
         else np.arange(len(y), dtype=float))
    y, t = y[ok], t[ok]
    out = dict(clear=False, dead_time=0.0, tau=0.0, settling_time=0.0, y_before=y_before,
               y_after=None, duration=0.0, n=int(len(y)), note="")
    if len(y) < 20 or y_before is None:
        out["note"] = f"too few shots ({len(y)}) to see how the signal follows"
        return out
    t = (t - t[0]) / rate
    out["duration"] = float(t[-1])
    tail = y[int(len(y) * 2 / 3):]
    y_after = float(np.mean(tail))
    sem = float(np.std(tail) / math.sqrt(len(tail)))
    noise = float(np.std(tail))
    out["y_after"] = y_after
    jump = y_before - y_after
    if abs(jump) < 5 * max(sem, 1e-300) or abs(jump) < 0.5 * noise / math.sqrt(10):
        out["note"] = (f"the move changed the signal too little ({y_before:.3g} -> {y_after:.3g}, "
                       f"noise {noise:.2g}) to time it")
        return out
    # blocks of ~1/40 of the record against the noise of single shots
    nb = max(len(y) // 40, 1)
    m = len(y) // nb
    tb = t[: m * nb].reshape(m, nb).mean(1)
    yb = y[: m * nb].reshape(m, nb).mean(1)
    best = None
    T = t[-1] if t[-1] > 0 else 1.0
    dt = T / max(len(y) - 1, 1)
    for d in np.linspace(0, 0.7 * T, 50):
        for tau in np.concatenate([[0.0], np.geomspace(dt, T / 2, 30)]):
            after = tb >= d
            decay = np.exp(-np.clip(tb - d, 0, None) / tau) if tau > 0 else np.zeros_like(tb)
            model = np.where(after, y_after + jump * decay, y_before)
            r = float(((yb - model) ** 2).sum())
            if best is None or r < best[0]:
                best = (r, d, tau)
    _, d, tau = best
    # already followed in the first block: faster than we can see
    if d <= tb[0] and tau <= dt:
        out.update(clear=True, note=f"the signal followed within the first shots (< {tb[0] + dt:.2g} s)")
        out["settling_time"] = 0.0
        return out
    out.update(clear=True, dead_time=float(d), tau=float(tau), settling_time=float(d + 3 * tau))
    if d + 3 * tau > 0.7 * T:
        out["note"] = "the signal had not settled within the record; measure longer (latency_exposure)"
    return out


def _nearest_order(points, start):
    """`points` in an order that keeps the moves short (nearest neighbour
    from `start`, in steps)."""
    left = list(points)
    out, here = [], np.asarray(start, float)
    while left:
        k = int(np.argmin([np.linalg.norm(p - here) for p in left]))
        here = left.pop(k)
        out.append(here)
    return out


def parse_setup(axes, follow=None, limits=10, prior=None):
    """Adjustables, start values, steps, bounds and followers from
    ``Scans.optimize``'s arguments (reads the current values)."""
    from eco.elements.protocols import resolve_lazy

    if not axes:
        raise ValueError("optimize: give at least one axis, [adjustable, step]")
    adjustables, steps, bounds = [], [], []
    n = len(axes)
    limits = np.broadcast_to(np.asarray(limits, float), (n,))
    prior_steps = dict(zip(prior.get("axes", []), prior.get("steps", []))) if prior else {}
    for spec, lim in zip(axes, limits):
        spec = list(spec) if isinstance(spec, (list, tuple)) else [spec]
        if len(spec) not in (1, 2, 3, 4):
            raise ValueError(f"optimize: axis {spec!r}: [adjustable, step] or [adjustable, step, (low, high)]")
        adj = resolve_lazy(spec[0])
        if len(spec) == 1 or spec[1] is None:
            key = _match_key(_name(adj), prior_steps)
            if key is None:
                raise ValueError(
                    f"optimize: {_name(adj)}: no step given"
                    + (" and the prior does not know this axis" if prior else " (give [adjustable, step])")
                )
            spec = [spec[0], prior_steps[key]] + spec[2:]
        step = float(spec[1])
        if not step > 0:
            raise ValueError(f"optimize: {_name(adj)}: step must be > 0")
        start = float(adj.get_current_value())
        if len(spec) == 2:
            low, high = start - lim * step, start + lim * step
        else:
            low, high = (spec[2] if len(spec) == 3 else spec[2:4])
            low, high = float(low), float(high)
        alow, ahigh = _adjustable_limits(adj)
        low, high = max(low, alow), min(high, ahigh)
        if not low <= start <= high:
            raise ValueError(f"optimize: {_name(adj)} is at {start}, outside its range {(low, high)}")
        adjustables.append(adj)
        steps.append(step)
        bounds.append((low, high))
    start = np.array([float(a.get_current_value()) for a in adjustables])

    def axis_index(obj, what):
        obj = resolve_lazy(obj)
        for i, adj in enumerate(adjustables):
            if adj is obj:
                return i
        raise ValueError(f"optimize: follow: {what} {_name(obj)} is not one of the axes")

    calibrate, followers, follower_adjs = [], [], []
    for key, value in (follow or {}).items():
        if isinstance(value, str):
            if value != "calibrate":
                raise ValueError(f'optimize: follow={{{_name(key)}: {value!r}}}: "calibrate" or a dict')
            calibrate.append(axis_index(key, "calibrated axis"))
            continue
        follower = resolve_lazy(key)
        if any(follower is a for a in adjustables):
            raise ValueError(
                f"optimize: follow: {_name(follower)} is an axis; give it \"calibrate\" "
                "or leave it out of the axes"
            )
        coef = np.zeros(n)
        for axis, c in dict(value).items():
            coef[axis_index(axis, "axis")] = float(c)
        followers.append((float(follower.get_current_value()), coef, _adjustable_limits(follower)))
        follower_adjs.append(follower)
    if calibrate and not len(calibrate) < n:
        raise ValueError("optimize: follow: at least one axis must stay free")
    return SimpleNamespace(
        adjustables=adjustables + follower_adjs,
        names=[_name(a) for a in adjustables],
        follower_names=[_name(a) for a in follower_adjs],
        start=start,
        steps=np.array(steps),
        bounds=np.array(bounds),
        followers=followers,
        calibrate=calibrate,
    )


# --------------------------------------------------------------------------
# models


def fit_quadratic(U, y, yerr, center, dims, radius=PROBE_RADIUS, sigma=0.0, full=True):
    """Weighted local quadratic fit in the coordinates `dims` around `center`:
    returns dict(a, g, H, se_H, dims, n) or None if under-determined. Points
    are weighted by 1/(yerr^2 + sigma^2) and a Gaussian of `radius` steps."""
    dims = list(dims)
    k = len(dims)
    if not len(y) or not k:
        return None
    D = U[:, dims] - center[dims]
    dist2 = (D**2).sum(1)
    keep = dist2 <= (3 * radius) ** 2
    pairs = [(i, j) for i in range(k) for j in range(i + 1, k)] if full else []
    p = 1 + 2 * k + len(pairs)
    if keep.sum() < p + 2:
        if full:
            return fit_quadratic(U, y, yerr, center, dims, radius, sigma, full=False)
        return None
    D, yy, ee, d2 = D[keep], y[keep], yerr[keep], dist2[keep]
    cols = [np.ones(len(yy))] + [D[:, i] for i in range(k)] + [0.5 * D[:, i] ** 2 for i in range(k)]
    cols += [D[:, i] * D[:, j] for i, j in pairs]
    A = np.column_stack(cols)
    w = np.exp(-0.5 * d2 / radius**2) / (ee**2 + sigma**2 + 1e-300)
    sw = np.sqrt(w)
    Aw = A * sw[:, None]
    if np.linalg.matrix_rank(Aw) < p:
        if full:
            return fit_quadratic(U, y, yerr, center, dims, radius, sigma, full=False)
        return None
    coef, *_ = np.linalg.lstsq(Aw, yy * sw, rcond=None)
    resid = (yy - A @ coef) * sw
    dof = max(len(yy) - p, 1)
    scale = max(float(resid @ resid) / dof, 1.0)
    cov = np.linalg.pinv(Aw.T @ Aw) * scale
    se = np.sqrt(np.clip(np.diag(cov), 0, None))
    H = np.zeros((k, k))
    se_H = np.zeros((k, k))
    H[np.arange(k), np.arange(k)] = coef[1 + k : 1 + 2 * k]
    se_H[np.arange(k), np.arange(k)] = se[1 + k : 1 + 2 * k]
    for (i, j), c, s in zip(pairs, coef[1 + 2 * k :], se[1 + 2 * k :]):
        H[i, j] = H[j, i] = c
        se_H[i, j] = se_H[j, i] = s
    return dict(a=coef[0], g=coef[1 : 1 + k], H=H, se_H=se_H, dims=dims, n=int(keep.sum()), full=bool(pairs))


class GaussianProcess:
    """Small GP (squared-exponential, one length per dimension, constant
    mean at the low end of the data) for the check phase and the landscape plots.
    Lengths in steps."""

    def __init__(self, X, y, yerr, lengths, amplitude=None, mean=None):
        self.X = np.asarray(X, float)
        self.y = np.asarray(y, float)
        self.noise2 = np.asarray(yerr, float) ** 2 + 1e-12
        self.lengths = np.asarray(lengths, float)
        # away from the data the signal may be anything from the lowest to
        # the highest value measured: the mean at the low end, that range as
        # spread (so unexplored space always allows a better maximum, until
        # it is measured)
        self.mean = float(np.percentile(y, 2)) if mean is None else mean
        if amplitude is None:
            amplitude = max(float(np.max(y) - self.mean), float(np.std(y)))
        self.amp2 = amplitude**2 + 1e-12
        K = self._k(self.X, self.X) + np.diag(self.noise2)
        self.L = np.linalg.cholesky(K + 1e-10 * self.amp2 * np.eye(len(K)))
        self.alpha = np.linalg.solve(self.L.T, np.linalg.solve(self.L, self.y - self.mean))

    def _k(self, A, B):
        d = (A[:, None, :] - B[None, :, :]) / self.lengths
        return self.amp2 * np.exp(-0.5 * (d**2).sum(-1))

    def log_likelihood(self):
        r = self.y - self.mean
        return float(-0.5 * r @ self.alpha - np.log(np.diag(self.L)).sum())

    def predict(self, Xs):
        Xs = np.atleast_2d(np.asarray(Xs, float))
        Ks = self._k(Xs, self.X)
        mu = self.mean + Ks @ self.alpha
        v = np.linalg.solve(self.L, Ks.T)
        var = np.clip(self.amp2 - (v**2).sum(0), 0, None)
        return mu, np.sqrt(var)

    @classmethod
    def fitted(cls, X, y, yerr, lengths, per_axis=False):
        """The best of a few overall scalings of `lengths`, by likelihood;
        with `per_axis` then each length on its own as well (two rounds), so
        a flat axis gets a long length and a steep one a short one."""
        best = None
        for f in (0.5, 0.7, 1.0, 1.4, 2.0, 3.0):
            try:
                gp = cls(X, y, yerr, np.asarray(lengths) * f)
            except np.linalg.LinAlgError:
                continue
            ll = gp.log_likelihood()
            if best is None or ll > best[0]:
                best = (ll, gp)
        if best is None or not per_axis:
            return None if best is None else best[1]
        ll, gp = best
        L = gp.lengths.copy()
        for _ in range(2):
            for i in range(len(L)):
                for f in (0.5, 0.7, 1.4, 2.0):
                    L2 = L.copy()
                    L2[i] = float(np.clip(L2[i] * f, 0.3, 60.0))
                    try:
                        g = cls(X, y, yerr, L2)
                    except np.linalg.LinAlgError:
                        continue
                    if g.log_likelihood() > ll:
                        ll, gp, L = g.log_likelihood(), g, L2
        return gp

    def pick_uncertain(self, Xs, n, noise2):
        """Indices of up to `n` of the points `Xs` that together reduce the
        model's uncertainty most: one at a time the most uncertain, then
        the others' uncertainty as if it had been measured (with noise
        `noise2`; the GP's variance does not depend on the values). Returns
        (indices, sd of all `Xs` before)."""
        Xs = np.atleast_2d(np.asarray(Xs, float))
        Ks = self._k(Xs, self.X)
        V = np.linalg.solve(self.L, Ks.T)
        var = np.clip(self.amp2 - (V**2).sum(0), 0, None)
        sd0 = np.sqrt(var)
        picks, conds = [], []
        for _ in range(min(int(n), len(Xs))):
            k = int(np.argmax(var))
            if not var[k] > 0:
                break
            picks.append(k)
            c = self._k(Xs, Xs[k : k + 1])[:, 0] - V.T @ V[:, k]
            for cp, den in conds:
                c = c - cp * cp[k] / den
            den = var[k] + noise2
            conds.append((c, den))
            var = np.clip(var - c**2 / den, 0, None)
        return picks, sd0


# --------------------------------------------------------------------------
# the strategy


class _Plan:
    """What ``AdaptiveDriver`` takes from a strategy's ``plan``."""

    def __init__(self, positions, exposures, ndim):
        self.positions = np.asarray(positions, float).reshape(len(exposures), ndim)
        self.exposures = list(exposures)

    def __len__(self):
        return len(self.exposures)


class Optimizer:
    """Maximises a noisy signal over `start`-centred axes; see the module
    docstring. The ``AdaptiveDriver`` strategy interface: ``plan``, ``add``,
    ``ndim``, ``n_initial``, ``n_points``, ``yerr``, ``exposure_model``,
    ``summary``. All arrays per axis; `followers` as built by
    ``parse_setup`` ((start, coefficients per axis, limits) each)."""

    def __init__(
        self, start, steps, bounds, names=None, followers=(), calibrate=(),
        exposure=1, repeats=3, pairs=True, max_step=4.0, cycles=4, check=5,
        restarts=1, seed=0, verbose=True, follower_names=None,
        explore=False, explore_level=0.3, explore_tol=0.1, explore_batch=5,
        prior=None, find_steps=False, find_latency=None, latency_exposure=10,
    ):
        self.start = np.asarray(start, float)
        self.steps = np.asarray(steps, float)
        self.n = len(self.start)
        self.names = list(names) if names else [f"axis{i}" for i in range(self.n)]
        self.follower_names = (
            list(follower_names) if follower_names else [f"follower{i}" for i in range(len(followers))]
        )
        self.explore = bool(explore)
        self.explore_level = float(explore_level)
        self.explore_tol = float(explore_tol)
        self.explore_batch = max(int(explore_batch), 1)
        self.explore_result = None
        self.prior = prior
        self.find_steps = bool(find_steps)
        self.find_result = None  # per axis: what find_steps found
        # index of the axis whose move is timed, or None
        self.find_latency = find_latency
        self.latency_exposure = float(latency_exposure)
        self.latency = None  # what find_latency found
        self.series_of = None  # driver: issued index -> (samples, pulse ids) or None
        self._quick_mode = False
        self._model_gp = None  # (n_points, GaussianProcess) for predict/landscape
        self.bounds = np.asarray(bounds, float).reshape(self.n, 2)
        bounds = self.bounds
        self.ubounds = (bounds - self.start[:, None]) / self.steps[:, None]  # in steps
        self.followers = list(followers)
        self.calibrate = list(calibrate)
        self.ndim = self.n + len(self.followers)
        self.exposure_base = exposure
        self.exposure_model = SimpleNamespace(overhead=0.0)  # the driver sets it
        self.motion = None
        self.repeats = max(int(repeats), 1)
        self.pairs = pairs
        self.max_step = float(max_step)
        self.cycles = int(cycles)
        self.check = int(check)
        self.restarts = int(restarts)
        self.verbose = verbose
        self.rng = np.random.default_rng(seed)
        self.n_initial = 10**6  # the whole first batch (the probe)

        self.cal = None  # calibration of the `calibrate` axes, once done
        self.free = list(range(self.n))
        self.model = None  # last quadratic fit (dict, see fit_quadratic)
        self._L = np.full(self.n, 3.0)  # GP lengths in steps, from the fits
        self.directions = []  # (vector in steps over all axes, curvature)
        self.best_u = np.zeros(self.n)
        self.best_y = None
        self.sigma = 0.0
        self.unexplored = []  # check candidates: (u, mean, sd)
        self.check_result = None
        self.log = []  # what happened, for summary()

        self._U = np.zeros((0, self.n))
        self.y = np.zeros(0)
        self.yerr = np.zeros(0)
        self.phase = []
        self._issued = []  # [u, phase, y or None] per planned point, in order
        self._answered = 0  # issued points up to here have a value (or none)
        self._queue = []
        self._batch = []
        self._gen = self._algorithm()
        self._finished = False
        self._next_batch(first=True)

    # -- driver interface ------------------------------------------------------
    @property
    def n_points(self):
        return len(self.y)

    @property
    def x(self):
        return self.start + self._U * self.steps

    @property
    def finished(self):
        """The algorithm ran to its end (the best point is measured)."""
        return self._finished and not self._queue

    def absolute(self, u, complete=True):
        """Scan values (axes, then followers) of the point `u` (in steps);
        `complete`: set the calibrated axes from the free ones first."""
        u = self.complete(u) if complete else np.asarray(u, float)
        x = self.start + u * self.steps
        out = list(x)
        for f_start, coef, (low, high) in self.followers:
            out.append(float(np.clip(f_start + coef @ (x - self.start), low, high)))
        return np.array(out)

    def plan(self, n=1, position=None, reorder=None):
        if not self._queue and not self._finished:
            self._next_batch()
        take, self._queue = self._queue[:n], self._queue[n:]
        # points are clipped and completed when the algorithm makes them
        self._issued.extend([[u, phase, None] for u, phase in take])
        return _Plan(
            [self.absolute(u, complete=False) for u, _ in take],
            [self._exposure_of(phase) for _, phase in take], self.ndim,
        )

    def _exposure_of(self, phase):
        if phase == "latency":
            e = self.exposure_base * self.latency_exposure
            return int(round(e)) if isinstance(self.exposure_base, int) else e
        return self.exposure_base

    def add(self, x, y, yerr, exposure=None, refit=True):
        X = np.asarray(x, float).reshape(-1, self.ndim)
        for xi, yi, ei in zip(X, np.ravel(y), np.ravel(yerr)):
            u = (xi[: self.n] - self.start) / self.steps
            record = None
            for k in range(self._answered, len(self._issued)):
                if np.allclose(self._issued[k][0], u, atol=1e-6, rtol=0):
                    record = self._issued[k]
                    self._answered = k + 1  # points before it got no value
                    break
            phase = record[1] if record else "extra"
            if record is not None:
                record[2] = (float(yi), float(ei))
            self._U = np.vstack([self._U, u])
            self.y = np.append(self.y, float(yi))
            self.yerr = np.append(self.yerr, float(ei))
            self.phase.append(phase)

    def needs_final(self):
        """True if the scan ended early (budget): measure the best once."""
        return not self._finished and self.best_y is not None

    def final_plan(self):
        self._finished = True
        self._issued.append([self.best_u.copy(), "best", None])
        return _Plan([self.absolute(self.best_u)], [self.exposure_base], self.ndim)

    # -- generator plumbing ------------------------------------------------------
    def _next_batch(self, first=False):
        """Hand the measured values of the last batch to the algorithm and
        queue its next batch (nothing once it is done)."""
        try:
            if first:
                batch = next(self._gen)
            else:
                recs = self._issued[len(self._issued) - len(self._batch) :]
                ys = np.array([np.nan if r[2] is None else r[2][0] for r in recs])
                errs = np.array([np.nan if r[2] is None else r[2][1] for r in recs])
                batch = self._gen.send((ys, errs))
        except StopIteration:
            self._finished = True
            self._batch = []
            return
        self._batch = batch
        self._queue = list(batch)

    def _measure(self, points, phase):
        """Generator step: measure `points` (in steps); returns their values
        (NaN where no value came)."""
        points = [self.clip(p) for p in points]
        if not points:
            return np.zeros(0)
        ys, errs = yield [(p, phase) for p in points]
        # a value whose own spread is far above the usual one is mixed up
        # with the move (stale detector samples, a beam drop): once more
        typical = float(np.median(self.yerr)) if len(self.yerr) else 0.0
        bad = [k for k, e in enumerate(errs) if np.isfinite(e) and typical > 0
               and e > SUSPICIOUS_ERROR * typical and e > 3 * self.sigma]
        if bad:
            ys2, errs2 = yield [(points[k], phase) for k in bad]
            ys = np.array(ys, float)
            for k, y2, e2 in zip(bad, ys2, errs2):
                if np.isfinite(y2) and not e2 > errs[k]:
                    ys[k] = y2
        return ys

    # -- geometry ----------------------------------------------------------------
    def complete(self, u):
        """`u` with the calibrated axes set from the free ones."""
        u = np.array(u, float)
        if self.cal is not None:
            c, D, F = self.cal["center"], self.cal["D"], self.cal["F"]
            u[D] = c[D] + self.cal["K"] @ (u[F] - c[F])
        return u

    def clip(self, u):
        u = np.clip(np.asarray(u, float), self.ubounds[:, 0], self.ubounds[:, 1])
        u = self.complete(u)
        return np.clip(u, self.ubounds[:, 0], self.ubounds[:, 1])

    def _line_range(self, u, v):
        """(t_min, t_max) of u + t v inside the bounds (free axes)."""
        lo, hi = -math.inf, math.inf
        for i in np.flatnonzero(np.abs(v) > 1e-12):
            a = (self.ubounds[i, 0] - u[i]) / v[i]
            b = (self.ubounds[i, 1] - u[i]) / v[i]
            lo, hi = max(lo, min(a, b)), min(hi, max(a, b))
        return lo, hi

    def _say(self, text):
        self.log.append(text)
        if self.verbose:
            print(f"optimize: {text}")

    # -- noise and models ----------------------------------------------------------
    def _update_sigma(self):
        """Noise of one measurement: pooled spread of repeated points, at
        least the typical error the feedback reports."""
        groups = {}
        for u, y, ph in zip(self._U, self.y, self.phase):
            if ph in ("probe", "best", "find") and np.isfinite(y):
                groups.setdefault(tuple(np.round(u, 6)), []).append(y)
        ss, dof = 0.0, 0
        for v in groups.values():
            if len(v) > 1:
                ss += float(np.sum((np.array(v) - np.mean(v)) ** 2))
                dof += len(v) - 1
        rep = math.sqrt(ss / dof) if dof else 0.0
        err = float(np.median(self.yerr)) if len(self.yerr) else 0.0
        self.sigma = max(rep, err, 1e-12 * (abs(float(np.nanmax(np.abs(self.y)))) if len(self.y) else 1.0))

    def _ok(self):
        return np.isfinite(self.y)

    def _refit(self, center, calibrate=False):
        """Quadratic model around `center`, directions, and with `calibrate`
        (probes only: centred, structured data) the calibration if possible."""
        if self._quick_mode:
            return  # the prior's model is kept while it is being used
        ok = self._ok()
        dims = self.free if self.cal is not None else list(range(self.n))
        if self.cal is not None:
            # only points on the calibrated relation describe the profile
            D = self.cal["D"]
            on = np.array([np.abs(self.complete(u)[D] - u[D]).max() < 0.5 for u in self._U], bool)
            ok = ok & on
        m = fit_quadratic(self._U[ok], self.y[ok], self.yerr[ok], center, dims, sigma=self.sigma, full=self.pairs)
        if m is None:
            if not self.directions:
                self.directions = [(np.eye(self.n)[i], 0.0) for i in self.free]
            return
        self.model = dict(m, center=center.copy())
        peak = max(abs(self.best_y or 0.0), self.sigma)
        for k, i in enumerate(m["dims"]):
            h = -m["H"][k, k]
            if h > 0:
                self._L[i] = math.sqrt(peak / h)
        if calibrate and self.cal is None and self.calibrate:
            self._try_calibration(center)
        self._set_directions()

    def _try_calibration(self, center):
        m = self.model
        if not m["full"]:
            self._say("calibration needs the pair probes (pairs=True); the axes stay free")
            self.calibrate = []
            return
        dims = m["dims"]
        D = [dims.index(i) for i in self.calibrate]
        F = [k for k in range(len(dims)) if k not in D]
        H, se = m["H"], m["se_H"]
        HDD = H[np.ix_(D, D)]
        eig = np.linalg.eigvalsh(HDD)
        # a significant maximum along every calibrated axis
        if not (eig.max() < 0 and np.all(np.diag(HDD) < -3 * np.diag(se[np.ix_(D, D)]))):
            self._say("no clear maximum along " + ", ".join(self.names[i] for i in self.calibrate)
                      + " yet; calibrating later")
            return
        Hinv = np.linalg.inv(HDD)
        # away from its own maximum the coupling of a calibrated axis is
        # biased (f = field * waveform(delay): cross terms field' * waveform'
        # that are no timing at all): only near it
        offset = -Hinv @ m["g"][D]
        if np.abs(offset).max() > CALIBRATION_OFFSET:
            self._say(
                ", ".join(self.names[i] for i in self.calibrate)
                + f" not near its best yet ({np.abs(offset).max():.1f} steps away); calibrating later"
            )
            return
        K = -Hinv @ H[np.ix_(D, F)]  # steps per step
        # u_D = c_D + K (u_F - c_F), c_D: the calibrated axes' best at the centre
        c = center.copy()
        c[self.calibrate] = center[self.calibrate] + offset
        self.cal = dict(center=c, D=np.array(self.calibrate), F=np.array([dims[k] for k in F]), K=K)
        self.free = [dims[k] for k in F]
        self.follow_coefficients = {}
        for a, d in enumerate(self.calibrate):
            coefs = {self.names[f]: float(K[a, b] * self.steps[d] / self.steps[f]) for b, f in enumerate(self.free)}
            self.follow_coefficients[self.names[d]] = coefs
            terms = " ".join(f"{c:+.4g}*d({n})" for n, c in coefs.items())
            self._say(f"calibrated: d({self.names[d]}) = {terms}; it follows from now on")
        # the best point moves onto the calibrated relation
        self.best_u = self.complete(self.best_u)

    def _set_directions(self):
        m = self.model
        dims = m["dims"]
        H = m["H"]
        if self.cal is not None and set(self.calibrate) <= set(dims):
            # profile over the calibrated axes: Schur complement
            D = [dims.index(i) for i in self.calibrate]
            F = [k for k in range(len(dims)) if k not in D]
            H = H[np.ix_(F, F)] - H[np.ix_(F, D)] @ np.linalg.inv(H[np.ix_(D, D)]) @ H[np.ix_(D, F)]
            dims = [dims[k] for k in F]
        lam, vec = np.linalg.eigh(H)
        order = np.argsort(-np.abs(lam))
        self.directions = []
        for k in order:
            v = np.zeros(self.n)
            v[dims] = vec[:, k]
            self.directions.append((v, float(lam[k])))
        self.newton = None
        g = m["g"] if list(m["dims"]) == list(dims) else None
        if g is not None and lam.max() < 0:
            step = -np.linalg.solve(H, g)
            norm = float(np.linalg.norm(step))
            if 0.3 < norm < 3 * self.max_step:
                v = np.zeros(self.n)
                v[dims] = step / norm
                self.newton = v

    def eigen_axes(self):
        """[(direction over all axes in steps, curvature per step^2,
        {axis name: component in axis units})] of the last model."""
        out = []
        for v, lam in self.directions:
            out.append((v, lam, {self.names[i]: float(v[i] * self.steps[i]) for i in range(self.n) if abs(v[i]) > 1e-9}))
        return out

    # -- the algorithm -------------------------------------------------------------
    def _algorithm(self):
        self._restarts_left = self.restarts
        if self.find_steps:
            yield from self._find_all_steps()
        if self.find_latency is not None:
            yield from self._find_latency()
        if self.prior is not None:
            center = yield from self._quick()
            optimise = False  # the prior's model already did that
        else:
            center = np.zeros(self.n)
            optimise = True
        while True:
            if optimise:
                yield from self._probe(center)
                center, f = yield from self._local(center, self.best_y)
                if self.calibrate and self.cal is None:
                    # the calibration needs the calibrated axes at their best:
                    # one line along each before the final probe
                    for d in self.calibrate:
                        center, f = yield from self._line(center, f, np.eye(self.n)[d])
                        if f > self.best_y:
                            self.best_u, self.best_y = center.copy(), f
                yield from self._probe(center, final=True)
                if self.cal is not None and self._calibrated_late:
                    center, _ = yield from self._local(center, self.best_y, cycles=1)
            found = yield from (self._explore(center) if self.explore else self._check(center))
            if found is None or self._restarts_left <= 0:
                break
            self._restarts_left -= 1
            self._say(f"better maximum found ({found[1]:.4g}): optimising from there")
            center = self.clip(found[0])
            self.best_u, self.best_y = center.copy(), found[1]
            optimise = True
        yield from self._measure([self.best_u] * self.repeats, "best")
        ys = self.y[[i for i, ph in enumerate(self.phase) if ph == "best"]][-self.repeats :]
        ys = ys[np.isfinite(ys)]
        if len(ys):
            self._say(f"best point measured {len(ys)}x: {np.mean(ys):.4g} +- {np.std(ys):.2g}")
        self._store()

    # -- find_steps: step and limits per axis ---------------------------------------
    def _find_all_steps(self):
        """Before the optimisation: the noise at the start, then axis by axis
        the step (going up in decades from the given one, 1-2-5) and the
        limits (going on until the signal falls off). The axes are then
        counted in the steps found and limited to the limits found."""
        center = np.zeros(self.n)
        ys = yield from self._measure([center] * self.repeats, "find")
        self._update_sigma()
        ys = ys[np.isfinite(ys)]
        if not len(ys):
            self._say("find_steps: no signal at the start; keeping the given steps")
            return
        f0 = float(np.mean(ys))
        self.best_u, self.best_y = center.copy(), f0
        self._say(f"find_steps: start {f0:.4g}, noise {self.sigma:.2g}")
        self.find_result = {}
        for i in range(self.n):
            res = yield from self._find_axis(i, f0)
            self.find_result[self.names[i]] = res
            # at once: the axis sits at its centre (0 in either unit) while the
            # others are searched, and its move tolerance follows the step found
            self._rescale_axis(i, res["step"], res["low"], res["high"])
        self._store()

    def _find_axis(self, i, f0):
        """One axis, in the given step's units around the start: returns
        dict(step, low, high) in axis units (absolute low/high) and what
        was seen."""
        e = np.eye(self.n)[i]
        hint = float(self.steps[i])
        sigma = max(self.sigma, 1e-300)
        signal = abs(f0)
        target = max(4 * sigma, 0.1 * signal)  # "a clear change"
        lo_b, hi_b = self.ubounds[i]
        seen = []  # (t in given steps, value)
        prev_h, prev_change, found_h, change = 0.0, 0.0, None, 0.0
        k = 0
        while True:
            h = (1, 2, 5)[k % 3] * 10 ** (k // 3)
            k += 1
            if h > max(hi_b, -lo_b):
                break
            pts = [t for t in (h, -h) if lo_b <= t <= hi_b]
            if not pts:
                break
            ys = yield from self._measure([t * e for t in pts], "find")
            seen += [(t, y) for t, y in zip(pts, ys) if np.isfinite(y)]
            ok = [abs(y - f0) for y in ys if np.isfinite(y)]
            change = max(ok) if ok else 0.0
            if change >= target:
                found_h = h
                break
            prev_h, prev_change = h, change
        name = self.names[i]
        if found_h is None:
            self._say(
                f"find_steps: {name}: no clear change up to {prev_h * hint:.3g}; "
                "keeping the given step and range"
            )
            return dict(step=hint, low=self.start[i] + lo_b * hint, high=self.start[i] + hi_b * hint,
                        found=False, seen=seen)
        # change ~ h^p between the last two: refine to a 10 % change
        want = max(0.1 * signal, target) if signal > 4 * sigma else target
        if prev_change > 2 * sigma and prev_h > 0:
            p = math.log(change / prev_change) / math.log(found_h / prev_h)
            p = min(max(p, 1.0), 2.0)
        else:
            p = 2.0  # near a maximum the change grows with the square
        step_t = found_h * (want / change) ** (1 / p)
        step_t = min(max(step_t, prev_h if prev_h else found_h / 2.5), found_h)
        # limits: on each side until the signal falls off (or the range ends)
        limits = {}
        for side in (+1, -1):
            peak, prev_y, t_end = f0, None, None
            t = 2 * step_t
            for _ in range(12):
                tt = side * t
                if not lo_b <= tt <= hi_b:
                    break
                (y,) = yield from self._measure([tt * e], "find")
                if np.isfinite(y):
                    seen.append((tt, y))
                    peak = max(peak, y)
                    fallen = y < self.explore_level * peak
                    floor = prev_y is not None and abs(y - prev_y) < 3 * sigma and peak - y > 3 * target
                    if fallen or floor:
                        t_end = t
                        break
                    prev_y = y
                t *= 2
            reach = 1.5 * t_end if t_end is not None else (hi_b if side > 0 else -lo_b)
            reach = max(reach, 3 * step_t)
            limits[side] = min(reach, hi_b) if side > 0 else max(-reach, lo_b)
        low = self.start[i] + limits[-1] * hint
        high = self.start[i] + limits[+1] * hint
        step = step_t * hint
        self._say(f"find_steps: {name}: step {step:.3g}, range {low:.6g} .. {high:.6g}")
        return dict(step=step, low=low, high=high, found=True, seen=seen)

    def _rescale_axis(self, i, step, low, high):
        """Count axis i in `step` from now on, within (low, high)."""
        scale = step / self.steps[i]
        self._U[:, i] = self._U[:, i] / scale
        for rec in self._issued:
            rec[0] = np.array(rec[0], float)
            rec[0][i] /= scale
        self.best_u[i] /= scale
        self._L[i] /= scale
        self.steps[i] = step
        self.bounds[i] = (low, high)
        self.ubounds[i] = ((low - self.start[i]) / step, (high - self.start[i]) / step)

    # -- find_latency: how long after a move the signal follows ----------------------
    def _find_latency(self):
        """Measure the start, then a move along the latency axis that
        changes the signal clearly (2 steps), measured `latency_exposure`
        times as long; the shots of that point (driver: ``series_of``) give
        the dead time and time constant after the move."""
        i = int(self.find_latency)
        center = np.zeros(self.n)
        (y0,) = yield from self._measure([center], "latency_ref")
        target = 2.0 * np.eye(self.n)[i]
        lo, hi = self.ubounds[i]
        if not lo <= target[i] <= hi:
            target = -target
        yield from self._measure([target], "latency")
        k = max(j for j, rec in enumerate(self._issued) if rec[1] == "latency")
        series = self.series_of(k) if self.series_of is not None else None
        if series is None:
            self._say("find_latency: needs shot-resolved (bs) feedback; skipped")
            return
        samples, ids = series
        if not np.isfinite(y0):
            self._say("find_latency: no value at the start; skipped")
            return
        self.latency = step_response(samples, ids, y_before=float(y0))
        r = self.latency
        if not r["clear"]:
            self._say(f"find_latency: {r['note']}")
        else:
            self._say(
                f"find_latency: dead time {r['dead_time']:.3g} s, time constant {r['tau']:.3g} s "
                f"-> settling time {r['settling_time']:.3g} s"
            )
        self._store()

    # -- quick: from a stored model ------------------------------------------------
    def _quick(self):
        """With a `prior` (a stored optimisation or map): no probe of all
        pairs. The centre is measured (noise), the calibrated axes are
        searched alone (time zero may have moved) and then follow with the
        stored coefficients, and line searches run along the stored
        directions. Returns the centre reached."""
        self._quick_mode = True
        self._apply_prior_model()
        center = np.zeros(self.n)
        ys = yield from self._measure([center] * self.repeats, "probe")
        self._update_sigma()
        ys = ys[np.isfinite(ys)]
        self.best_u = center.copy()
        self.best_y = float(np.mean(ys)) if len(ys) else -math.inf
        if self.calibrate:
            for d in self.calibrate:
                center, f = yield from self._line(center, self.best_y, np.eye(self.n)[d])
                if f > self.best_y:
                    self.best_u, self.best_y = center.copy(), f
            K = self._prior_follow_matrix()
            if K is None:
                self._say("the stored model has no follow coefficients for "
                          + ", ".join(self.names[i] for i in self.calibrate)
                          + "; searched as free axes")
                for d in self.calibrate:
                    self.directions.append((np.eye(self.n)[d], 0.0))
                self.calibrate = []
            else:
                self._set_calibration(center, K)
                self.best_u = self.complete(self.best_u)
                terms = "; ".join(
                    f"d({d}) = " + " ".join(f"{c:+.4g}*d({n})" for n, c in coefs.items())
                    for d, coefs in self.follow_coefficients.items()
                )
                self._say(f"follows with the stored coefficients: {terms}")
        center, _ = yield from self._local(center, self.best_y, newton=False)
        self._quick_mode = False
        self._store()
        return center

    def _set_calibration(self, center, K):
        """The calibrated axes follow the free ones: u_D = c_D + K (u_F - c_F)
        around `center` (its calibrated axes at their best)."""
        D = list(self.calibrate)
        F = [i for i in range(self.n) if i not in D]
        self.cal = dict(center=np.array(center, float), D=np.array(D), F=np.array(F), K=np.asarray(K, float))
        self.free = F
        self.follow_coefficients = {
            self.names[d]: {self.names[f]: float(K[a, b] * self.steps[d] / self.steps[f]) for b, f in enumerate(F)}
            for a, d in enumerate(D)
        }

    def _prior_follow_matrix(self):
        """K (steps per step) for the calibrated axes from the prior's
        follow coefficients (axis units), None if it has none for them."""
        coefs = self.prior.get("follow_coefficients") or {}
        D = list(self.calibrate)
        F = [i for i in range(self.n) if i not in D]
        K = np.zeros((len(D), len(F)))
        for a, d in enumerate(D):
            key = _match_key(self.names[d], coefs)
            if key is None:
                return None
            row = coefs[key]
            for b, f in enumerate(F):
                k2 = _match_key(self.names[f], row)
                if k2 is not None:
                    K[a, b] = float(row[k2]) * self.steps[f] / self.steps[d]
        return K

    def _apply_prior_model(self):
        """Directions (axis units, so other steps work) and GP lengths of
        the prior, on these axes; axes it does not know get their own
        direction."""
        p = self.prior
        free = [i for i in range(self.n) if i not in self.calibrate]
        dirs = []
        for d in p.get("directions") or []:
            v = np.zeros(self.n)
            for name, comp in (d.get("components") or {}).items():
                i = _match_name(name, self.names)
                if i is not None and i in free:
                    v[i] = float(comp) / self.steps[i]
            norm = float(np.linalg.norm(v))
            if norm > 1e-12:
                dirs.append((v / norm, float(d.get("curvature_per_step2", 0.0)) / norm**2))
        for i in free:
            if all(abs(v[i]) < 1e-9 for v, _ in dirs):
                dirs.append((np.eye(self.n)[i], 0.0))
        dirs.sort(key=lambda d: -abs(d[1]))
        self.directions = dirs
        self.newton = None
        lengths = p.get("lengths") or {}
        for i, name in enumerate(self.names):
            key = _match_key(name, lengths)
            if key is not None and lengths[key]:
                self._L[i] = float(lengths[key]) / self.steps[i]

    # -- explore: map the region around the optimum ------------------------------
    def _explore_extents(self, base):
        """Half-width of the region along each direction (steps): as far as
        the quadratic model keeps the signal above `explore_level` of the
        peak (above `base`), so flat directions reach far and steep ones
        not."""
        peak = max((self.best_y or 0.0) - base, self.sigma)
        out = []
        for v, lam in self.directions:
            if lam < 0:
                out.append(math.sqrt(2 * (1 - self.explore_level) * peak / -lam))
            else:
                out.append(2 * self.max_step)  # flat or convex: no idea yet
        return np.clip(np.array(out), 1.0, 20.0)

    def _region_candidates(self, center, half_widths, n=3000):
        """Random points in the ellipsoid with these half-widths along the
        directions around `center` (calibrated axes follow), and whether
        the ellipsoid already covers the limits on every free axis."""
        V = np.array([v for v, _ in self.directions])  # (k, n)
        k = len(V)
        g = self.rng.normal(size=(n, k))
        g /= np.linalg.norm(g, axis=1, keepdims=True)
        r = self.rng.random(n) ** (1.0 / k)
        T = g * r[:, None] * half_widths
        C = np.array([self.clip(center + t @ V) for t in T])
        reach = np.sqrt(((half_widths[:, None] * V) ** 2).sum(0))  # per axis
        lo, hi = self.ubounds[:, 0], self.ubounds[:, 1]
        covered = all(center[i] - reach[i] <= lo[i] and center[i] + reach[i] >= hi[i] for i in self.free)
        return C, covered

    def _explore_gp(self, ok):
        """The GP for exploring: lengths per axis fitted (by likelihood) when
        the data has grown by a quarter since the last fit, reused between
        (fitting them is the expensive part)."""
        X, y = self._U[ok], self.y[ok]
        yerr = np.maximum(self.yerr[ok], 0.3 * self.sigma)
        last = getattr(self, "_explore_fit", None)
        if last is not None and len(y) < 1.25 * last[0]:
            try:
                return GaussianProcess(X, y, yerr, last[1])
            except np.linalg.LinAlgError:
                pass
        gp = GaussianProcess.fitted(X, y, yerr, self.lengths() if last is None else last[1], per_axis=True)
        if gp is not None:
            self._explore_fit = (len(y), gp.lengths.copy())
            self.gp_lengths = gp.lengths.copy()
        return gp

    def _explore(self, center):
        """Map the signal around the optimum: in a region shaped by the
        directions' curvature, batches where the model (GP through all
        points) is most uncertain, among points where it still allows a
        signal above `explore_level`; the region widens once it is mapped to
        `explore_tol` of the signal, until it covers the limits. Ends with
        the budget, or when everything is mapped. Returns (u, value) of a
        clearly better maximum (another local optimisation there), or None."""
        if not self.directions:
            self.directions = [(np.eye(self.n)[i], 0.0) for i in self.free]
        center = self.clip(center)
        scale, n_batches = 1.0, 0
        best_before = self.best_y
        self._say("explore: mapping around the optimum (ends with the budget or when mapped)")
        while True:
            ok = self._ok()
            if ok.sum() < 5:
                return None
            gp = self._explore_gp(ok)
            if gp is None:
                return None
            base = float(np.percentile(self.y[ok], 2))
            span = max(self.best_y - base, 3 * self.sigma)
            level = base + self.explore_level * (self.best_y - base)
            C, covered = self._region_candidates(center, scale * self._explore_extents(base))
            mu, sd = gp.predict(C)
            relevant = mu + 2 * sd >= level
            largest = float(sd[relevant].max()) if relevant.any() else 0.0
            if largest < self.explore_tol * span:
                if covered or scale >= 8:
                    self.explore_result = (
                        f"mapped: within the {'limits' if covered else 'region'} the model's uncertainty is "
                        f"below {self.explore_tol:.0%} of the signal wherever it allows more than "
                        f"{self.explore_level:.0%} of the peak"
                    )
                    self._say(f"explore: {self.explore_result}")
                    self._store()
                    return None
                scale *= 1.6
                self._say(f"explore: region mapped ({self.n_points} points); widening it to {scale:.2g}x")
                continue
            idx = np.flatnonzero(relevant)
            picks, _ = gp.pick_uncertain(C[idx], self.explore_batch, self.sigma**2)
            pts = _nearest_order([C[idx[k]] for k in picks], self._U[-1] if len(self._U) else center)
            ys = yield from self._measure(pts, "explore")
            n_batches += 1
            for p, y in zip(pts, ys):
                if not np.isfinite(y) or not y > self.best_y:
                    continue
                if y > best_before + 3 * self.sigma and self._restarts_left > 0:
                    self.explore_result = f"found a better point ({y:.4g} > {best_before:.4g})"
                    self._store()
                    return self.clip(p), float(y)
                self.best_u, self.best_y = self.clip(p), float(y)
            if n_batches % 4 == 0:
                self._say(
                    f"explore: {self.n_points} points, largest uncertainty {largest / span:.0%} of the signal, "
                    f"region {scale:.2g}x, best {self.best_y:.4g}"
                )
            self._store()

    def _probe(self, center, final=False):
        was_calibrated = self.cal is not None
        center = self.clip(center)
        pts = [center] * self.repeats
        free = self.free
        for i in free:
            for s in (1, -1):
                pts.append(center + s * np.eye(self.n)[i])
        if self.pairs:
            for a in range(len(free)):
                for b in range(a + 1, len(free)):
                    e = np.eye(self.n)
                    pts.append(center + e[free[a]] + e[free[b]])
                    pts.append(center + e[free[a]] - e[free[b]])
        ys = yield from self._measure(pts, "probe")
        self._update_sigma()
        rep = ys[: self.repeats]
        rep = rep[np.isfinite(rep)]
        if len(rep):
            # the centre is the best point so far; its repeats are a better
            # estimate of its value than a line search's fitted one
            self.best_u, self.best_y = self.clip(center), float(np.mean(rep))
        self._refit(self.clip(center), calibrate=True)
        self._calibrated_late = final and not was_calibrated and self.cal is not None
        if self.cal is not None and not was_calibrated:
            self.best_u = self.complete(self.best_u)
        self._store()

    def _first_step(self, lam, f):
        """First move of a line search along a direction of curvature `lam`
        (per step^2) at signal `f`: the move that changes the signal by
        ~LINE_DROP by the model, between 0.3 and max_step; 1 step when the
        curvature is not known."""
        if not lam or not np.isfinite(f) or lam >= 0:
            return 1.0
        return float(np.clip(math.sqrt(2 * LINE_DROP * max(abs(f), 10 * self.sigma) / abs(lam)), 0.3, self.max_step))

    def _local(self, center, f, cycles=None, newton=True, quiet=False):
        """Line-search cycles from `center` (value `f`) along the directions;
        returns (centre, value) reached. The global best follows.

        A cycle gaining less than 2 noise or STOP_GAIN of the signal ends.
        With a stored model (quick mode) the directions are its, nearly
        independent: a cycle after the first searches only those that still
        gained something."""
        center = self.clip(center)
        active = None  # quick mode: indices still worth searching
        for cycle in range(self.cycles if cycles is None else cycles):
            before = f
            dirs = list(self.directions)
            if newton and getattr(self, "newton", None) is not None:
                dirs = [(self.newton, 0.0)] + dirs
            gains = []
            for k, (v, lam) in enumerate(dirs):
                if active is not None and k not in active:
                    gains.append(0.0)
                    continue
                f_before = f
                center, f = yield from self._line(center, f, v, t0=self._first_step(lam, f))
                gains.append(f - f_before)
                if f > self.best_y:
                    self.best_u, self.best_y = center.copy(), f
            gain = f - before
            if not quiet:
                self._say(f"cycle {cycle + 1}: {f:.4g} (gain {gain:+.3g}, noise {self.sigma:.2g})")
            if gain < max(2 * self.sigma, STOP_GAIN * abs(f)):
                break
            if self._quick_mode:
                worth = max(2 * self.sigma, STOP_GAIN * abs(f) / 3)
                active = {k for k, g in enumerate(gains) if g > worth}
                if not active:
                    break
            self._refit(center)
            self._store()
        return center, f

    def _line(self, center, f0, v, t0=1.0):
        """RCDS-style line search from `center` (value `f0`) along `v`, first
        move `t0` (steps); returns (centre, value): the line's maximum if
        better, else the start."""
        sigma = self.sigma
        tmin, tmax = self._line_range(center, v)
        ts, fs = [0.0], [f0]

        def at(t):
            return self.clip(center + t * v)

        cap = max(self.max_step, t0)

        def bracket(sign):
            t, step = 0.0, t0
            best_f = max(fs)
            while len(ts) < LINE_MAX_POINTS:
                t_new = t + sign * min(step, cap)
                t_new = min(max(t_new, tmin), tmax)
                if abs(t_new - t) < 1e-9:
                    return
                (f,) = yield from self._measure([at(t_new)], "line")
                if not np.isfinite(f):
                    return
                ts.append(t_new)
                fs.append(f)
                if f < best_f - 3 * sigma:
                    return
                best_f = max(best_f, f)
                t, step = t_new, step * GOLD

        yield from bracket(+1)
        forward_better = max(fs[1:], default=-math.inf) > fs[0]
        if not forward_better:
            yield from bracket(-1)
        # fill the bracket to at least 6 points
        lo, hi = min(ts), max(ts)
        if hi - lo > 1e-9 and len(ts) < 6:
            fill = [t for t in np.linspace(lo, hi, 8)[1:-1] if min(abs(t - s) for s in ts) > 0.3 * min(t0, 1.0)]
            fill = fill[: 6 - len(ts)]
            if fill:
                ys = yield from self._measure([at(t) for t in fill], "line")
                for t, f in zip(fill, ys):
                    if np.isfinite(f):
                        ts.append(t)
                        fs.append(f)
        t_best, f_best = self._line_peak(np.array(ts), np.array(fs), sigma)
        if f_best > f0:
            return at(t_best), f_best
        return center, f0

    @staticmethod
    def _line_peak(ts, fs, sigma):
        """Maximum along a line: vertex of a parabola through the points (one
        round of outlier removal) if it is concave and inside, else the best
        point -- as (t, value); the value is the fitted one."""
        i = int(np.argmax(fs))
        if len(ts) >= 4 and np.ptp(ts) > 0:
            keep = np.ones(len(ts), bool)
            for _ in range(2):
                c = np.polyfit(ts[keep], fs[keep], 2)
                r = fs - np.polyval(c, ts)
                new = np.abs(r) < max(3 * sigma, 1e-300) * 1.5
                if new.sum() < 4 or (new == keep).all():
                    break
                keep = new
            if c[0] < 0:
                t = -c[1] / (2 * c[0])
                if ts.min() <= t <= ts.max():
                    return float(t), float(np.polyval(c, t))
            return float(ts[i]), float(np.polyval(c, ts[i]))
        return float(ts[i]), float(fs[i])

    # -- check for a better maximum ----------------------------------------------
    def lengths(self):
        """GP length per axis in steps, from the model's curvature (a
        Gaussian peak of height f has curvature -f/l^2)."""
        return np.clip(self._L, 1.0, 20.0)

    def gp(self):
        ok = self._ok()
        if ok.sum() < 5:
            return None
        return GaussianProcess.fitted(self._U[ok], self.y[ok], np.maximum(self.yerr[ok], 0.3 * self.sigma), self.lengths())

    def candidates(self, n=CHECK_CANDIDATES):
        """Random points within the bounds (free axes; calibrated ones follow)."""
        lo, hi = self.ubounds[:, 0], self.ubounds[:, 1]
        lo = np.where(np.isfinite(lo), lo, -20.0)
        hi = np.where(np.isfinite(hi), hi, 20.0)
        U = lo + (hi - lo) * self.rng.random((n, self.n))
        return np.array([self.clip(u) for u in U])

    def _check(self, center):
        """Up to `check` points, one at a time: the model (GP through all
        points) is refitted after each, the next point is where its upper
        bound is highest. Returns (u, value) of a clearly better point, or
        None."""
        measured = []
        best_before_check = self.best_y
        for i in range(self.check):
            gp = self.gp()
            if gp is None:
                return None
            C = self.candidates()
            mu, sd = gp.predict(C)
            ucb = mu + 2 * sd
            threshold = self.best_y + 2 * self.sigma
            order = np.argsort(-ucb)
            self.unexplored = [(C[k], float(mu[k]), float(sd[k])) for k in order[:20] if ucb[k] > threshold]
            if not self.unexplored:
                break
            k = order[0]
            if i == 0:
                self._say(f"check: a better maximum is possible (bound {ucb[k]:.3g} > best {self.best_y:.3g})")
            (y,) = yield from self._measure([C[k]], "check")
            if not np.isfinite(y):
                continue
            measured.append(y)
            u = self.clip(C[k])
            mu_k = float(mu[k])
            if y <= self.best_y + 3 * self.sigma and y > mu_k + 3 * self.sigma + SURPRISE * sd[k]:
                # higher than the model expected there: the flank of another
                # maximum? a short local search from it
                self._say(f"check: {y:.3g} where {mu_k:.3g} was expected -- searching around it")
                best_before = self.best_y
                u, y = yield from self._local(u, y, cycles=2, newton=False, quiet=True)
                if self.best_y > best_before:  # the global best moved there
                    y = self.best_y
            if y > self.best_y - 1e-12 and y > best_before_check + 3 * self.sigma:
                self.check_result = f"found a better point ({y:.4g} > {best_before_check:.4g})"
                self._store()
                return u, float(y)
        if not measured:
            self.check_result = "the model allows no clearly better maximum within the limits"
        elif self.unexplored:
            self.check_result = (
                f"{len(measured)} check point(s) measured, none better (highest {max(measured):.4g}); "
                f"{len(self.unexplored)} candidate(s) still allow a better maximum"
            )
        else:
            self.check_result = (
                f"{len(measured)} check point(s) measured, none better (highest {max(measured):.4g}); "
                "the model now allows no clearly better maximum"
            )
        self._say(f"check: {self.check_result}")
        self._store()
        return None

    # -- results -------------------------------------------------------------------
    @property
    def all_names(self):
        """Axis names, then follower names: the scan's adjustables."""
        return self.names + self.follower_names

    def best(self):
        """{axis or follower name: value} of the best point."""
        return dict(zip(self.all_names, map(float, self.absolute(self.best_u))))

    def parameters(self):
        """What is stored in the scan (scan_parameters["optimize"]): the
        summary values, and under "state" all data and the model (what
        ``load`` and ``prior=`` read)."""
        out = {
            "axes": self.names,
            "start": self.start.tolist(),
            "steps": self.steps.tolist(),
            "best": self.absolute(self.best_u).tolist(),
            "best_value": self.best_y,
            "noise": self.sigma,
            "phases": list(self.phase),
            "check": self.check_result,
        }
        if self.explore:
            out["explore"] = self.explore_result
        if self.directions:
            out["directions"] = [
                {"curvature_per_step2": lam, "components": comps} for _, lam, comps in self.eigen_axes()
            ]
        if self.cal is not None:
            out["follow_coefficients"] = self.follow_coefficients
        out["state"] = self.state()
        return out

    STATE_KIND = "eco.optimize"
    STATE_VERSION = 1

    def state(self):
        """Everything needed to rebuild this optimisation without the
        hardware (``from_state``): settings, every point in axis units, and
        the model (directions, calibration, lengths). JSON-able."""
        def floats(a):
            return [float(v) for v in np.ravel(a)]

        return {
            "kind": self.STATE_KIND,
            "version": self.STATE_VERSION,
            "mode": "explore" if self.explore else ("quick" if self.prior is not None else "optimize"),
            "axes": list(self.names),
            "followers": [
                {"name": name, "start": float(f0), "coefficients": floats(coef), "limits": floats(lim)}
                for name, (f0, coef, lim) in zip(self.follower_names, self.followers)
            ],
            "start": floats(self.start),
            "steps": floats(self.steps),
            "bounds": [floats(b) for b in self.bounds],
            "calibrate": [self.names[i] for i in self.calibrate],
            "calibration": None if self.cal is None else {
                "center": floats(self.cal["center"]),
                "D": [int(i) for i in self.cal["D"]],
                "F": [int(i) for i in self.cal["F"]],
                "K": [floats(r) for r in np.atleast_2d(self.cal["K"])],
            },
            "follow_coefficients": getattr(self, "follow_coefficients", None) if self.cal is not None else None,
            "directions": [
                {"vector": floats(v), "curvature_per_step2": float(lam), "components": comps}
                for v, lam, comps in self.eigen_axes()
            ],
            # GP lengths in axis units: the scale on which the signal changes
            "lengths": {n: float(l * st) for n, l, st in zip(self.names, self.lengths(), self.steps)},
            # the map's own lengths (per axis, fitted), in axis units
            "map_lengths": None if getattr(self, "gp_lengths", None) is None else {
                n: float(l * st) for n, l, st in zip(self.names, self.gp_lengths, self.steps)
            },
            "settings": {
                "exposure": self.exposure_base, "repeats": self.repeats, "pairs": self.pairs,
                "max_step": self.max_step, "cycles": self.cycles, "check": self.check,
                "restarts": self.restarts, "explore_level": self.explore_level,
                "explore_tol": self.explore_tol,
            },
            "best": self.best(),
            "best_value": None if self.best_y is None else float(self.best_y),
            "noise": float(self.sigma),
            "check": self.check_result,
            "explore": self.explore_result,
            "find_steps": None if not self.find_result else {
                name: {"step": float(r["step"]), "low": float(r["low"]), "high": float(r["high"]),
                       "found": bool(r["found"])}
                for name, r in self.find_result.items()
            },
            "latency": self.latency,
            "points": {
                "x": [floats(self.absolute(u, complete=False)) for u in self._U],
                "y": floats(self.y),
                "yerr": floats(self.yerr),
                "phase": list(self.phase),
            },
        }

    @classmethod
    def from_state(cls, state):
        """An ``Optimizer`` with the data and model of `state` (``state()``,
        e.g. from a stored file), finished: for ``summary``, ``landscape``,
        ``predict``, ``points`` and as a ``prior``."""
        st = state
        followers = [
            (f["start"], np.asarray(f["coefficients"], float), tuple(f["limits"])) for f in st.get("followers", [])
        ]
        settings = st.get("settings", {})
        names = st["axes"]
        opt = cls(
            st["start"], st["steps"], st["bounds"], names=names, followers=followers,
            follower_names=[f["name"] for f in st.get("followers", [])],
            calibrate=[names.index(n) for n in st.get("calibrate", []) if n in names],
            exposure=settings.get("exposure", 1), repeats=settings.get("repeats", 3),
            pairs=settings.get("pairs", True), max_step=settings.get("max_step", 4.0),
            cycles=settings.get("cycles", 4), check=0, restarts=0, verbose=False,
            explore=st.get("mode") == "explore", explore_level=settings.get("explore_level", 0.3),
            explore_tol=settings.get("explore_tol", 0.1),
        )
        opt._queue, opt._batch, opt._finished = [], [], True
        pts = st.get("points", {})
        X = np.asarray(pts.get("x", []), float).reshape(-1, opt.ndim)
        opt._U = (X[:, : opt.n] - opt.start) / opt.steps if len(X) else np.zeros((0, opt.n))
        opt.y = np.asarray(pts.get("y", []), float)
        opt.yerr = np.asarray(pts.get("yerr", []), float)
        opt.phase = list(pts.get("phase", []))
        opt.sigma = float(st.get("noise") or 0.0)
        cal = st.get("calibration")
        if cal:
            opt.cal = {k: np.asarray(cal[k], float if k in ("center", "K") else int) for k in ("center", "D", "F", "K")}
            opt.free = [int(i) for i in cal["F"]]
            opt.follow_coefficients = st.get("follow_coefficients") or {}
        opt.directions = [(np.asarray(d["vector"], float), float(d["curvature_per_step2"])) for d in st.get("directions", [])]
        for i, name in enumerate(names):
            length = (st.get("lengths") or {}).get(name)
            if length:
                opt._L[i] = float(length) / opt.steps[i]
        map_lengths = st.get("map_lengths")
        if map_lengths and all(n in map_lengths for n in names):
            opt.gp_lengths = np.array([float(map_lengths[n]) / st_ for n, st_ in zip(names, opt.steps)])
        best = st.get("best") or {}
        opt.best_u = opt.position_u({k: v for k, v in best.items() if k in names}) if best else np.zeros(opt.n)
        opt.best_y = st.get("best_value")
        opt.check_result = st.get("check")
        opt.explore_result = st.get("explore")
        opt.find_result = st.get("find_steps")
        opt.latency = st.get("latency")
        return opt

    # -- positions, model and the measured points ---------------------------------
    _POINT_KEYS = ("value", "error", "phase", "point")

    def axis_index(self, key):
        """Index of an axis given by its name (full, or its last parts) or
        by the adjustable itself."""
        name = key if isinstance(key, str) else _name(key)
        i = _match_name(name, self.names)
        if i is None:
            raise KeyError(f"{name!r} is not one of the axes {self.names}")
        return i

    def position_u(self, position):
        """`position` in steps from the start: a point number, a dict
        {axis: value} (axes left out are at the best point; calibrated axes
        follow unless given), or values per axis (followers after them are
        ignored)."""
        if isinstance(position, (int, np.integer)):
            return self._U[int(position)].copy()
        if isinstance(position, dict):
            u = self.best_u.copy()
            given = []
            for key, value in position.items():
                if key in self._POINT_KEYS:
                    continue
                if isinstance(key, str) and _match_name(key, self.names) is None and \
                        _match_name(key, self.follower_names) is not None:
                    continue  # a follower moves with the axes
                i = self.axis_index(key)
                u[i] = (float(value) - self.start[i]) / self.steps[i]
                given.append(i)
            if self.cal is not None and not set(int(d) for d in self.cal["D"]) & set(given):
                u = self.complete(u)
            return u
        x = np.asarray(position, float).ravel()
        return (x[: self.n] - self.start) / self.steps

    def _positions(self, position):
        """(array of u, single?) for one position or a list of them: a
        flat list/array of numbers is one position (values per axis)."""
        if isinstance(position, (dict, int, np.integer)):
            return np.atleast_2d(self.position_u(position)), True
        if np.ndim(position) == 1 and all(isinstance(v, (int, float, np.number)) for v in position):
            return np.atleast_2d(self.position_u(position)), True
        return np.array([self.position_u(p) for p in position]), False

    def model_gp(self):
        """The GP through all points with a length per axis (kept until a
        point is added): the map ``predict`` and ``landscape`` use."""
        if self._model_gp is not None and self._model_gp[0] == self.n_points:
            return self._model_gp[1]
        ok = self._ok()
        gp = None
        if ok.sum() >= 5:
            start = getattr(self, "gp_lengths", None)
            gp = GaussianProcess.fitted(
                self._U[ok], self.y[ok], np.maximum(self.yerr[ok], 0.3 * self.sigma),
                self.lengths() if start is None else start, per_axis=True,
            )
        self._model_gp = (self.n_points, gp)
        return gp

    def predict(self, position):
        """(mean, sd) of the signal the model expects at `position` (see
        ``position_u``; a list of them gives arrays)."""
        U, single = self._positions(position)
        gp = self.model_gp()
        if gp is None:
            raise ValueError("too few points for a model")
        mu, sd = gp.predict(U)
        return (float(mu[0]), float(sd[0])) if single else (mu, sd)

    def points(self, above=None, near=None, phase=None, n=None):
        """The measured points as dicts {adjustable name: value, ...,
        "value", "error", "phase", "point"}: by value, highest first, or with
        `near` ({axis: value}) by distance from it (in steps over the axes
        given). `above`: only values above it; `phase`: only that phase
        ("probe", "line", "check", "explore", "best"); `n`: at most n."""
        rows = []
        for k, (u, y, e, ph) in enumerate(zip(self._U, self.y, self.yerr, self.phase)):
            if not np.isfinite(y) or (above is not None and y <= above) or (phase and ph != phase):
                continue
            row = dict(zip(self.all_names, map(float, self.absolute(u, complete=False))))
            row.update(value=float(y), error=float(e), phase=ph, point=k)
            rows.append(row)
        if near is not None:
            idx = [self.axis_index(key) for key in near]
            target = np.array([(float(v) - self.start[i]) / self.steps[i] for i, v in zip(idx, near.values())])
            rows.sort(key=lambda r: float(np.linalg.norm(self._U[r["point"]][idx] - target)))
        else:
            rows.sort(key=lambda r: -r["value"])
        return rows[:n] if n else rows

    def _store(self):
        cb = getattr(self, "on_update", None)
        if cb is not None:
            cb()

    def summary(self):
        best = "none" if self.best_y is None else f"{self.best_y:.4g}"
        lines = [f"optimize: {self.n_points} points, best {best} (noise {self.sigma:.2g})"]
        for name, s, b, st in zip(self.names, self.start, self.absolute(self.best_u), self.steps):
            lines.append(f"  {name:30s} {s:+.6g} -> {b:+.6g}  ({(b - s) / st:+.2f} steps)")
        for (f_start, _, _), b in zip(self.followers, self.absolute(self.best_u)[self.n :]):
            lines.append(f"  {'(follower)':30s} {f_start:+.6g} -> {b:+.6g}")
        if self.cal is not None:
            for d, coefs in self.follow_coefficients.items():
                lines.append(f"  {d} follows: " + ", ".join(f"{c:+.4g} per {n}" for n, c in coefs.items()))
        if self.directions:
            lines.append("  directions (curvature per step^2; components in axis units per step):")
            for k, (v, lam, comps) in enumerate(self.eigen_axes()):
                # small components by their share of the direction, not in axis
                # units (a delay in seconds is ~1e-14 per step)
                comp = ", ".join(
                    f"{n} {c:+.3g}" for n, c in comps.items() if abs(v[self.names.index(n)]) > 1e-3
                )
                lines.append(f"    dir{k}: {lam:+.3g}   {comp}")
        if self.check_result:
            lines.append(f"  check: {self.check_result}")
        if self.explore_result:
            lines.append(f"  explore: {self.explore_result}")
        if self.find_result:
            lines.append("  find_steps (step, range):")
            for name, r in self.find_result.items():
                mark = "" if r["found"] else "   (no clear change: given step kept)"
                lines.append(f"    {name:30s} {r['step']:.3g}   {r['low']:.6g} .. {r['high']:.6g}{mark}")
        if self.latency:
            r = self.latency
            if r.get("clear") and not r.get("note"):
                lines.append(f"  latency: dead time {r['dead_time']:.3g} s, time constant {r['tau']:.3g} s")
            else:
                lines.append(f"  latency: {r.get('note')}")
        return "\n".join(lines)

    # -- plots -----------------------------------------------------------------------
    PHASE_COLORS = {"probe": "C0", "line": "C1", "check": "C3", "explore": "C4", "best": "C2", "extra": "C7"}

    def plot_progress(self, fig):
        """Live plot: signal per point coloured by phase, best so far."""
        ax = fig.add_subplot(111)
        y = self.y
        idx = np.arange(len(y))
        for ph, col in self.PHASE_COLORS.items():
            m = np.array([p == ph for p in self.phase], bool)
            if m.any():
                ax.errorbar(idx[m], y[m], self.yerr[m], fmt=".", color=col, label=ph)
        if len(y):
            ax.plot(idx, np.fmax.accumulate(np.where(np.isfinite(y), y, -np.inf)), "k-", lw=0.8, label="highest so far")
        ax.set_xlabel("point")
        ax.set_ylabel("signal")
        ax.legend(fontsize="small")

    def landscape(self, fig=None, dims=None, at=None, axes=None, resolution=60):
        """The measured field: signal of every point against its projection
        on each eigen-direction (``axes=True``: against each axis, the
        default for a map), and the model's mean and uncertainty on a plane
        through the best point (or through `at`, a position as for
        ``predict``), all measured points projected onto it. The plane: the
        two strongest directions, or the two axes `dims` (names or indices;
        for a map by default the two axes on which the signal changes
        fastest). Slices hide maxima off the plane: the uncertainty map says
        where the data is thin."""
        import matplotlib.pyplot as plt

        fig = fig or plt.figure(figsize=(12, 7))
        axes = self.explore if axes is None else axes
        origin = self.best_u if at is None else self.position_u(at)
        rel = self._U - origin
        e = np.eye(self.n)
        if axes or not self.directions:
            top = [(e[i], self.names[i], i) for i in range(self.n)]
        else:
            top = [(v, f"dir{k} (steps)", None) for k, (v, _) in enumerate(self.directions)]
        gs = fig.add_gridspec(2, max(len(top), 2))
        for k, (v, label, i) in enumerate(top):
            ax = fig.add_subplot(gs[0, k])
            proj = self.x[:, i] if i is not None else rel @ v
            for ph, col in self.PHASE_COLORS.items():
                m = np.array([p == ph for p in self.phase], bool)
                if m.any():
                    ax.plot(proj[m], self.y[m], ".", color=col, ms=4, label=ph)
            ax.set_xlabel(label.split(".")[-1] if i is not None else label, fontsize="small")
            if k == 0:
                ax.set_ylabel("signal")
                ax.legend(fontsize="x-small")
        gp = self.model_gp()
        free = [i for i in range(self.n) if self.cal is None or i not in {int(d) for d in self.cal["D"]}]
        if dims is None and axes and gp is not None and len(free) >= 2:
            # the two free axes on which the signal changes fastest (in
            # steps); calibrated axes follow on the plane
            dims = sorted(free, key=lambda i: gp.lengths[i])[:2]
        if dims is not None:
            idx = [self.axis_index(d) if isinstance(d, str) else int(d) for d in dims]
            vs = [e[i] for i in idx]
            # in axis units over the measured range (plus a little)
            grids = []
            for i in idx:
                lo, hi = np.nanmin(self._U[:, i]), np.nanmax(self._U[:, i])
                pad = 0.1 * (hi - lo) + 0.5
                grids.append(np.linspace(lo - pad, hi + pad, resolution) - origin[i])
            labels = [self.names[i] for i in idx]
            to_axis = [lambda t, i=i: self.start[i] + (origin[i] + t) * self.steps[i] for i in idx]
        else:
            dirs = [v for v, _ in self.directions]
            vs = (dirs + [e[0]])[:2] if len(dirs) >= 2 else [dirs[0], e[1 % self.n]]
            span = np.max(np.abs(rel)) if len(rel) else 5.0
            grids = [np.linspace(-span, span, resolution)] * 2
            labels = ["dir0 (steps)", "dir1 (steps)"]
            to_axis = [lambda t: t, lambda t: t]
        A, B = np.meshgrid(grids[0], grids[1])
        P = origin + A.ravel()[:, None] * vs[0] + B.ravel()[:, None] * vs[1]
        # calibrated axes follow on the plane, unless the plane spans one
        follow = self.cal is not None
        if follow and dims is not None and set(idx) & {int(d) for d in self.cal["D"]}:
            follow = False
        if follow:
            P = np.array([self.complete(p) for p in P])
        for col, what in ((0, "mean"), (1, "uncertainty")):
            ax = fig.add_subplot(gs[1, col])
            if gp is not None:
                mu, sd = gp.predict(P)
                img = (mu if what == "mean" else sd).reshape(A.shape)
                pc = ax.pcolormesh(to_axis[0](A), to_axis[1](B), img, shading="auto")
                fig.colorbar(pc, ax=ax, label=f"model {what}")
            ax.scatter(to_axis[0](rel @ vs[0]), to_axis[1](rel @ vs[1]), c=self.y, s=8, edgecolors="k", linewidths=0.3)
            ax.set_xlabel(labels[0], fontsize="small")
            ax.set_ylabel(labels[1], fontsize="small")
            where = "the best point" if at is None else "the given point"
            ax.set_title(f"model {what}, plane through {where}", fontsize="small")
        fig.tight_layout()
        return fig


# --------------------------------------------------------------------------
# the driver


def _move_all(adjustables, values, names, raise_errors=True, retries=1):
    """Move every adjustable to its value, all at once, and wait for all of
    them. A move that fails (e.g. a stage stopping a few tenths of a micron
    short) does not stop the others and is sent again (`retries` times);
    afterwards each one still off is reported with where it is and how far
    off. Returns {name: (target, now)} of those; raises (after waiting for
    all) if `raise_errors`."""
    todo = list(zip(adjustables, [float(v) for v in values], names))
    failed = {}
    for attempt in range(retries + 1):
        changers, failed = [], {}
        for adj, value, name in todo:
            try:
                changers.append((adj, value, name, adj.set_target_value(value)))
            except Exception as exc:
                failed[name] = (value, exc)
        for adj, value, name, ch in changers:
            try:
                ch.wait()
            except Exception as exc:
                failed[name] = (value, exc)
        todo = [(a, v, n) for a, v, n in todo if n in failed]
        if not todo:
            break
    report = {}
    for name, (value, exc) in failed.items():
        adj = adjustables[list(names).index(name)]
        try:
            now = float(adj.get_current_value())
        except Exception:
            now = float("nan")
        report[name] = (value, now)
        print(f"optimize: {name}: wanted {value:.8g}, now {now:.8g} (off by {now - value:+.3g}): "
              f"{type(exc).__name__}: {str(exc)[:160]}")
    if report and raise_errors:
        raise RuntimeError(f"optimize: {len(report)} move(s) did not arrive: {', '.join(report)}")
    return report


class _Results:
    """What an optimisation offers afterwards, live (``OptimizeDriver``,
    ``scan.optimizer``) and loaded from a file (``OptimizeResult``). Needs
    ``self.strategy`` (an ``Optimizer``) and ``self.adjustables``."""

    def best(self):
        """{adjustable name: value} of the best point (axes and followers)."""
        return self.strategy.best()

    def summary(self):
        return self.strategy.summary()

    def landscape(self, **kwargs):
        """See ``Optimizer.landscape``: dims=, at=, axes=."""
        return self.strategy.landscape(**kwargs)

    def predict(self, position):
        """(mean, sd) the model expects at `position`: {axis: value} (others
        at the best point, the delay following), a point number, values per
        axis, or a list of these."""
        return self.strategy.predict(position)

    def points(self, above=None, near=None, phase=None, n=None):
        """The measured points, best first (see ``Optimizer.points``)."""
        return self.strategy.points(above=above, near=near, phase=phase, n=n)

    def move_to_best(self, raise_errors=True):
        """Move all adjustables to the best point."""
        return self.move_to(self.strategy.best_u, _u=True, raise_errors=raise_errors)

    def start_values(self):
        """{adjustable name: value} where the optimisation started. (Not
        `start`: that is the counter protocol's, on the driver.)"""
        s = self.strategy
        return dict(zip(s.all_names, map(float, s.absolute(np.zeros(s.n), complete=False))))

    def move_to_start(self, raise_errors=True):
        """Move all adjustables (followers included) back to where the
        optimisation started."""
        s = self.strategy
        return self.move_to(np.zeros(s.n), _u=True, complete=False, raise_errors=raise_errors)

    def move_to(self, position, _u=False, complete=True, raise_errors=True):
        """Move all adjustables (followers along) to `position`: a point
        number or a row of ``points()``, or {axis: value} (other axes to the
        best point, calibrated axes following)."""
        s = self.strategy
        if _u:
            values = s.absolute(position, complete=complete)
        elif isinstance(position, (int, np.integer)):
            values = s.absolute(s._U[int(position)], complete=False)
        elif isinstance(position, dict) and "point" in position:
            values = s.absolute(s._U[int(position["point"])], complete=False)
        else:
            values = s.absolute(s.position_u(position), complete=False)
        return _move_all(self.adjustables, values, self.strategy.all_names, raise_errors=raise_errors)

    def virtual_axes(self):
        """The eigen-directions as ``AdjustableVirtual``s over all scan
        adjustables (followers move along), in steps from the best point:
        ``opt.virtual_axes()[0].mv(1.5)``, ``.tweak()``."""
        from eco.elements.adjustable import AdjustableVirtual

        s = self.strategy
        origin = s.best_u.copy()
        out = []
        for k, (v, _, _) in enumerate(s.eigen_axes()):
            def setter(t, v=v):
                return tuple(s.absolute(origin + t * v))

            def getter(*values, v=v):
                u = (np.asarray(values[: s.n], float) - s.start) / s.steps
                return float((u - origin) @ v)

            out.append(AdjustableVirtual(list(self.adjustables), getter, setter, name=f"optimize_dir{k}", unit="steps"))
        return out

    def state(self):
        """Data and model (see ``Optimizer.state``), e.g. for ``prior=``."""
        return self.strategy.state()


class OptimizeDriver(_Results, AdaptiveDriver):
    """``AdaptiveDriver`` for an ``Optimizer``: points anywhere, nothing
    learned about motion, the best point measured last (also when a budget
    ends the scan early), the strategy's state stored in the scan as
    ``scan_parameters["optimize"]`` and in a file (`state_file`, "auto": next
    to the counters' data). After the scan: ``scan.optimizer``."""

    def __init__(self, strategy, adjustables, feedback, n_pulses, budget=None, max_points=None, plot=True,
                 state_file="auto", description="", return_at_end="ask"):
        steps = list(strategy.steps) + [0.0] * len(strategy.followers)
        super().__init__(
            strategy, adjustables, [[a] for a in strategy.absolute(np.zeros(strategy.n))],
            feedback, n_pulses, budget=budget, max_points=max_points, batch=10**6,
            motion=None, plot=plot, resolution=[0.1 * s for s in steps], name="optimize",
        )
        self.description = "optimize"
        self.scan_description = description
        self.state_file_spec = state_file
        self.state_file = None
        strategy.on_update = self._store
        strategy.series_of = self._series_of
        self.return_at_end = "ask" if return_at_end == "unfinished" else return_at_end
        self._latency_applied = False
        self._final_added = False

    def _on_start(self, scan, **kwargs):
        super()._on_start(scan, **kwargs)
        scan.optimizer = self
        self.state_file = self._state_path()
        self._store()

    def move_tolerance(self, spec=0.1):
        """The scan's move_tolerance for these adjustables: an axis may end
        `spec` of its current step (float, a fraction) from the target, or
        an absolute amount per adjustable ({adjustable or name: amount});
        both together as (fraction, {...}) -- the larger counts. Followers
        get only an absolute amount. None: none."""
        if spec is None:
            return None
        frac, absolute = (spec if isinstance(spec, tuple) else
                          (None, spec) if isinstance(spec, dict) else (spec, {}))
        names = [str(n) for n in self.strategy.all_names]
        amounts = {}
        for key, value in (absolute or {}).items():
            k = None
            for i, adj in enumerate(self.adjustables):
                if adj is key:
                    k = i
            if k is None:
                k = _match_name(key if isinstance(key, str) else getattr(key, "name", key), names)
            if k is None:
                raise ValueError(f"move_tolerance: {key!r} is not one of {names}")
            amounts[k] = float(value)
        s = self.strategy

        def tolerance(i):
            tols = [amounts.get(i)]
            if frac and i < s.n:
                tols.append(abs(float(frac) * float(s.steps[i])))
            tols = [t for t in tols if t is not None]
            return max(tols) if tols else None

        return tolerance

    def _state_path(self):
        spec = self.state_file_spec
        if not spec:
            return None
        if spec != "auto":
            return Path(spec)
        from datetime import datetime

        mode = self.strategy.state()["mode"]
        return storage_dir() / f"{datetime.now():%Y-%m-%d_%H:%M:%S}.{mode}.json"

    def _store(self):
        scan = self._scan() if self._scan is not None else None
        params = None
        if scan is not None:
            try:
                params = self.strategy.parameters()
                if self.state_file is not None:
                    params["state_file"] = str(self.state_file)
                scan.set_scan_parameter("optimize", params)
            except Exception:
                pass
        self._apply_latency(scan)
        if self.state_file is not None:
            try:
                write_state(self.state_file, self.strategy.state(), description=self.scan_description)
            except Exception as exc:
                if not getattr(self, "_state_failed", False):
                    self._state_failed = True
                    print(f"optimize: could not store the state in {self.state_file} ({type(exc).__name__}: {exc})")

    def _series_of(self, step):
        """(samples, pulse ids) of the shots of scan step `step` from a bs
        feedback counter, None if the feedback has no shots (EPICS)."""
        counter = getattr(self._feedback, "counter", None)
        scan = self._scan() if self._scan is not None else None
        scan_bins = getattr(counter, "scan_bins", None)
        if scan is None or scan_bins is None:
            return None
        try:
            bins = scan_bins(scan)
            if bins is None:
                return None
            name = getattr(self._feedback, "channel", None) or next(iter(bins.channels))
            samples = [v for v in bins.bin(name, step)]
            ids = [i for i in bins.eventids(name, step)]
        except Exception:
            return None
        if not samples:
            return None
        samples = np.array([np.nan if v is None else float(np.mean(v)) for v in samples])
        ids = np.array([np.nan if i is None else float(i) for i in ids]) if len(ids) == len(samples) else None
        return samples, ids

    def _apply_latency(self, scan):
        """Once find_latency has a result: the scan's settling time is at
        least what it found."""
        r = self.strategy.latency
        if self._latency_applied or r is None or scan is None:
            return
        self._latency_applied = True
        if not r.get("clear"):
            return
        old = float(getattr(scan, "_settling_time", 0) or 0)
        new = old + float(r["settling_time"])  # it was measured after the old settling time
        if new > old:
            scan._settling_time = new
            print(f"optimize: settling time {old:.3g} s -> {new:.3g} s (find_latency)")

    def _refill(self, scan):
        super()._refill(scan)
        if self._done and not self._final_added and self.strategy.needs_final():
            self._final_added = True
            print("optimize: budget used up -- measuring the best point once more and ending there")
            self._append_steps(scan, self._steps_from_plan(self.strategy.final_plan()))

    def _update_expected(self, scan):
        # the strategy's own queue, not the (huge) batch size
        super()._update_expected(scan)
        queued = len(self.strategy._queue)
        remaining = self._remaining_points(scan)
        scan.extra_expected_steps = 0 if self._done else (
            queued if remaining is None else min(queued, remaining)
        )

    def _on_end(self, scan, **kwargs):
        self._store()
        super()._on_end(scan, **kwargs)
        if self.state_file is not None and not getattr(self, "_state_failed", False):
            print(
                f"optimize: data and model stored in {self.state_file}\n"
                f"  later: r = scans.load_optimization('{self.state_file}'); "
                "r.landscape(), r.predict({...}), r.points(); "
                f"scans.optimize(..., prior='{self.state_file}') to re-optimise quickly"
            )
        outcome = (scan.scan_info.get("outcome") or {}).get("state", "complete")
        result = self.result()
        print(result["text"])
        if self.plot:
            from eco.utilities import mainthread

            mainthread.on_main(self._draw_result)(result)
        self._end_question(complete=outcome == "complete")

    def result(self):
        """dict(start, best, change, percent, text): the signal at the start
        (its repeats) and at the optimum (the final repeats, else the
        model's best), and the change."""
        s = self.strategy
        at_start = [y for u, y, ph in zip(s._U, s.y, s.phase)
                    if ph in ("probe", "find", "latency_ref") and np.isfinite(y) and np.abs(u).max() < 1e-9]
        start = float(np.mean(at_start[: s.repeats])) if at_start else None
        finals = [y for y, ph in zip(s.y, s.phase) if ph == "best" and np.isfinite(y)][-s.repeats:]
        best = float(np.mean(finals)) if finals else s.best_y
        change = percent = None
        if start is not None and best is not None:
            change = best - start
            if abs(start) > 3 * s.sigma:
                percent = 100.0 * change / abs(start)
        def fmt(v):
            return "?" if v is None else f"{v:.4g}"
        text = f"optimize: signal at the start {fmt(start)} -> at the optimum {fmt(best)}"
        if change is not None:
            digits = 0 if percent is None or abs(percent) >= 10 else 1 if abs(percent) >= 1 else 2
            text += f" ({percent:+.{digits}f} %)" if percent is not None else f" ({change:+.3g})"
        return dict(start=start, best=best, change=change, percent=percent, text=text)

    def _draw_result(self, result):
        try:
            import matplotlib.pyplot as plt

            fig = plt.figure(num="optimize result")
            fig.clf()
            self.strategy.plot_progress(fig)
            ax = fig.axes[0]
            if result["start"] is not None:
                ax.axhline(result["start"], color="0.5", ls="--", lw=1, label="start")
            if result["best"] is not None:
                ax.axhline(result["best"], color="C2", ls="-", lw=1, label="optimum")
            ax.legend(fontsize="small")
            ax.set_title(result["text"].replace("optimize: ", ""), fontsize="small")
            fig.canvas.draw_idle()
            plt.show(block=False)
        except Exception as exc:
            print(f"optimize: result plot failed ({type(exc).__name__}: {exc})")

    def _end_question(self, complete):
        """Where to stay: `return_at_end` "ask" asks (complete: at the
        optimum unless told otherwise; unfinished: back to the start unless
        told otherwise), True goes back to the start, False stays."""
        mode = self.return_at_end
        if mode is False or mode is None:
            print("optimize: staying " + ("at the optimum." if complete else "at the last point measured."))
            return
        if mode is True:
            print("optimize: back to the start.")
            self.move_to_start(raise_errors=False)
            return
        import inputimeout

        from eco.acquisition.scan import _inputimeout_nonblocking

        timeout = 10
        has_best = self.strategy.best_y is not None
        if complete:
            prompt = (f"optimize: the adjustables are at the optimum. Stay there (y) or go back to the "
                      f"start (n)? Staying in {timeout} seconds. ")
            default, choices = "y", {"y": "stay", "n": "start"}
        else:
            prompt = ("optimize: the run did not finish -- the adjustables are at the last point measured, "
                      "NOT at the optimum. Move to the optimum (o), back to the start (s) or stay here (n)? "
                      f"Back to the start in {timeout} seconds. ")
            default, choices = "s", {"o": "best", "s": "start", "n": "stay"}
            if not has_best:
                choices.pop("o")
        try:
            answer = _inputimeout_nonblocking(prompt=prompt, timeout=timeout).strip().lower()[:1] or default
        except inputimeout.TimeoutOccurred:
            answer = default
        except KeyboardInterrupt:
            print("optimize: leaving everything where it is.")
            return
        except Exception as exc:  # no way to ask: do not move
            print(f"optimize: could not ask ({type(exc).__name__}: {exc}); leaving everything where it is.")
            return
        action = choices.get(answer, choices[default])
        if action == "start":
            print("optimize: back to the start.")
            self.move_to_start(raise_errors=False)
        elif action == "best":
            print("optimize: moving to the optimum.")
            self.move_to(self.strategy.best_u, _u=True, raise_errors=False)
        else:
            print("optimize: staying " + ("at the optimum." if complete else "here."))

    def _draw(self):
        try:
            import matplotlib.pyplot as plt

            if self._fig is None or not plt.fignum_exists(self._fig.number):
                self._fig = plt.figure(num="optimize")
            self._fig.clf()
            self.strategy.plot_progress(self._fig)
            self._fig.canvas.draw_idle()
            plt.show(block=False)
        except Exception as exc:
            if not getattr(self, "_plot_failed", False):
                self._plot_failed = True
                print(f"optimize: plot failed ({type(exc).__name__}: {exc})")


# --------------------------------------------------------------------------
# stored optimisations: files, load, prior


def write_state(path, state, description=""):
    """Write `state` (``Optimizer.state()``) as JSON, group-writable (see
    eco.utilities.datafiles); replaces the file atomically, so a reader
    never sees half of it."""
    import json
    import os

    from eco.utilities.datafiles import ensure_dir, ensure_group_writable

    path = Path(path)
    if not path.parent.exists():
        ensure_dir(path.parent)
    data = dict(state, description=description)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)
    ensure_group_writable(path)


def storage_dir():
    """Where optimisations are stored by default (next to the counters'
    data: ``counters.DEFAULT_STORAGE_DIR``)."""
    from eco.acquisition import counters

    directory = counters.DEFAULT_STORAGE_DIR
    if callable(directory):
        try:
            directory = directory()
        except Exception:
            directory = "./"
    return Path(directory)


def find_last(names, directory=None, max_files=500):
    """The newest stored optimisation or map (``*.optimize.json``,
    ``*.quick.json``, ``*.explore.json`` in `directory`, default
    storage_dir()) whose axes are the same as `names` (in any order;
    names match as in load()) and that has a model (directions); None if
    there is none."""
    import json

    directory = Path(directory) if directory is not None else storage_dir()
    try:
        files = [f for f in directory.glob("*.json")
                 if f.name.endswith((".optimize.json", ".quick.json", ".explore.json"))]
    except OSError:
        return None
    files.sort(key=lambda f: f.name, reverse=True)  # names start with the time
    names = [str(n) for n in names]
    for f in files[:max_files]:
        try:
            with open(f) as fh:
                state = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(state, dict) or state.get("kind") != Optimizer.STATE_KIND:
            continue
        axes = [str(a) for a in state.get("axes", [])]
        if len(axes) != len(names):
            continue
        hits = [_match_name(n, axes) for n in names]
        # finished far enough to have a model (an aborted find_steps has none)
        if None not in hits and len(set(hits)) == len(names) and state.get("directions"):
            return f
    return None


def read_state(source):
    """The state dict from `source`: a state file, a scan_info json (of a
    DAQ run), a dict (either), an ``OptimizeResult``/driver/scan, or an
    ``Optimizer``."""
    import json

    if isinstance(source, Optimizer):
        return source.state()
    if hasattr(source, "optimizer") and hasattr(source.optimizer, "strategy"):  # a scan
        source = source.optimizer
    if hasattr(source, "strategy") and isinstance(getattr(source, "strategy"), Optimizer):
        return source.strategy.state()
    if isinstance(source, (str, Path)):
        with open(source) as f:
            source = json.load(f)
    if not isinstance(source, dict):
        raise TypeError(f"not an optimisation state: {type(source).__name__}")
    if source.get("kind") == Optimizer.STATE_KIND:
        return source
    params = source.get("scan_parameters", source).get("optimize", source)
    if isinstance(params, dict) and isinstance(params.get("state"), dict):
        return params["state"]
    raise ValueError("no optimisation state in it (an optimize/explore json, or a scan_info with one)")


class OptimizeResult(_Results):
    """An optimisation or map loaded from its file (``load``): summary,
    landscape, predict, points, best -- and move_to/move_to_best/
    virtual_axes, for which the adjustables are found by name in the
    session (or given: ``adjustables=[...]``)."""

    def __init__(self, state, adjustables=None):
        self.state_dict = state
        self.strategy = Optimizer.from_state(state)
        self._adjustables = adjustables
        self.description = state.get("description", "")

    @property
    def adjustables(self):
        if self._adjustables is None:
            self._adjustables = [_resolve_name(n) for n in self.strategy.all_names]
        return self._adjustables

    def state(self):
        return self.state_dict

    def __repr__(self):
        head = f"{self.state_dict.get('mode', 'optimize')} result"
        if self.description:
            head += f" ({self.description})"
        return head + "\n" + self.summary()


def load(source, adjustables=None):
    """An ``OptimizeResult`` from a stored optimisation or map: its state
    file (printed at the end of the scan), a DAQ run's scan_info json, or a
    dict. Also ``Scans.load_optimization``."""
    return OptimizeResult(read_state(source), adjustables=adjustables)


def _resolve_name(name):
    """The adjustable with this eco name, from the session's namespace."""
    try:
        from IPython import get_ipython

        ns = get_ipython().user_ns
    except Exception:
        ns = {}
    import __main__

    parts = name.split(".")
    for root in (ns, vars(__main__)):
        if parts[0] in root:
            obj = root[parts[0]]
            try:
                for part in parts[1:]:
                    obj = getattr(obj, part)
                return obj
            except AttributeError:
                break
    raise LookupError(
        f"{name} is not in this session; pass the adjustables: load(..., adjustables=[...]) "
        "in the order of the stored axes and followers"
    )
