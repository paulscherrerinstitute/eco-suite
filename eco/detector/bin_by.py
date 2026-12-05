"""Binning a scan's shots by a second per-shot channel, live.

A rocking curve binned by the beam pointing: the angle is scanned in steps,
and *within* each step the shots are sorted by mon_opt's xpos, which jitters
from shot to shot. The result is a map, scan value x xpos bin.

``BsStreamCounter`` already puts every channel's shots into the same
per-step pulse-id windows, so the value, the normalization and the binning
channel of one step can be paired shot by shot by pulse id -- also for a
late channel (a Jungfrau ROI ~10 s after its pulse), which lands in the
step of its pulse. Nothing in escape or in the step mechanics changes: the
map is computed from the bins whenever it is asked for, during the scan
(the finished steps) or after it::

    roi = det_diff.intensity_roi.stream[1]          # one ROI per shot
    i0, xpos = mon_opt.intensity, mon_opt.xpos
    rock = BsStreamCounter([roi, i0, xpos], name="rock",
                           bin_by=dict(by=xpos, edges=np.linspace(-0.3, 0.3, 13),
                                       value=roi, norm=i0))
    scans.ascan(xrd.eta, 14.97, 15.03, 21, 300, counters=[daq, rock])
    m = rock.binned_by(xpos, np.linspace(-0.3, 0.3, 13), value=roi, norm=i0)
    m.values, m.counts, m.plot()

Each cell is a ratio of sums, sum(value) / sum(norm) over the cell's shots
(the robust choice against shots with little beam); without ``norm`` it is
the mean of ``value``. Cells with fewer than ``min_shots`` shots are NaN, so
the sparsely filled outer xpos bins do not show noise as signal.
"""
from dataclasses import dataclass, field

import numpy as np


def channel_name(channels, which):
    """The name of one of *channels* (a counter's bins: name -> Stream) given
    as its name, an escape Stream or an object with ``.stream`` (a
    ``DetectorBsStream``)."""
    if which is None:
        return None
    if isinstance(which, str):
        if which not in channels:
            raise KeyError(f"{which!r} is not a channel of this counter: {list(channels)}")
        return which
    stream = getattr(which, "stream", which)
    name = getattr(stream, "name", None)
    if name in channels:
        return name
    for key, s in channels.items():  # the same Stream under another key
        if s is stream or getattr(s, "_source", None) is getattr(stream, "_source", object()):
            return key
    raise KeyError(f"{name or which!r} is not a channel of this counter: {list(channels)}")


def _by_pulse(samples, ids):
    """{pulse id: float value} of one channel's shots in one step; shots
    without a pulse id or with a value that is not a finite scalar are left
    out."""
    out = {}
    for v, i in zip(samples, ids):
        if i is None:
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            a = np.asarray(v)
            if a.size != 1:
                raise ValueError(
                    "binning needs one number per shot; for an array channel pick an "
                    "element first, e.g. det_diff.intensity_roi.stream[1]"
                ) from None
            f = float(a.reshape(()))
        if np.isfinite(f):
            out[int(i)] = f
    return out


def bin_step(by, value, norm, edges):
    """Sums of one step: (sum of value, sum of norm, shots) per bin of *by*.

    by, value, norm: {pulse id: value} (norm may be None). Only pulses
    present in all of them count; shots outside the edges are dropped."""
    ids = set(by) & set(value)
    if norm is not None:
        ids &= set(norm)
    ids = sorted(ids)
    n = len(edges) - 1
    if not ids:
        return np.zeros(n), np.zeros(n), np.zeros(n, dtype=int)
    b = np.array([by[i] for i in ids])
    v = np.array([value[i] for i in ids])
    w = np.array([norm[i] for i in ids]) if norm is not None else np.ones(len(ids))
    k = np.digitize(b, edges) - 1
    k[b == edges[-1]] = n - 1  # the last edge belongs to the last bin
    ok = (k >= 0) & (k < n)
    k, v, w = k[ok], v[ok], w[ok]
    return (np.bincount(k, v, n), np.bincount(k, w, n), np.bincount(k, minlength=n))


@dataclass
class BinnedMap:
    """Shots of a scan binned by step and by a per-shot channel.

    values[step, bin]: sum(value)/sum(norm) (mean of value without norm),
    NaN below ``min_shots``; counts[step, bin]: shots; steps: the scan's
    value at each step (the step index where unknown); edges/centers: the
    bins of *by*."""

    steps: np.ndarray
    edges: np.ndarray
    values: np.ndarray
    counts: np.ndarray
    value_sum: np.ndarray
    norm_sum: np.ndarray
    names: dict = field(default_factory=dict)  # by, value, norm, scan: labels
    figure: object = None

    @property
    def centers(self):
        return 0.5 * (self.edges[1:] + self.edges[:-1])

    def total(self):
        """The plain rocking curve: every shot of a step, whatever its bin."""
        with np.errstate(invalid="ignore", divide="ignore"):
            return self.value_sum.sum(axis=1) / self.norm_sum.sum(axis=1)

    def plot(self, fig=None):
        """The map (scan value x bin) and the curve of each bin; draws into
        *fig* (cleared) or a new figure. Returns the figure."""
        import matplotlib.pyplot as plt

        if fig is None:
            fig = plt.figure(f"{self.names.get('value', 'value')} binned by {self.names.get('by', 'by')}",
                             figsize=(10, 4.2))
        fig.clf()
        ax_map, ax_cut = fig.subplots(1, 2)
        n = self.names
        scan_label = n.get("scan", "step")
        if len(self.steps):
            x = np.asarray(self.steps, dtype=float)
            dx = np.diff(x).mean() if len(x) > 1 else 1.0
            extent = (x[0] - dx / 2, x[-1] + dx / 2, self.edges[0], self.edges[-1])
            im = ax_map.imshow(self.values.T, origin="lower", aspect="auto", extent=extent,
                               interpolation="nearest")
            fig.colorbar(im, ax=ax_map)
            cmap = plt.get_cmap("viridis")
            for j, c in enumerate(self.centers):
                if np.isfinite(self.values[:, j]).any():
                    ax_cut.plot(x, self.values[:, j], ".-", color=cmap(j / max(1, len(self.centers) - 1)),
                                label=f"{c:.3g}", lw=1)
            ax_cut.plot(x, self.total(), "k-", lw=2, label="all shots")
            ax_cut.legend(fontsize="x-small", title=n.get("by", ""), title_fontsize="x-small", ncol=2)
        ratio = f"{n.get('value', 'value')} / {n['norm']}" if n.get("norm") else n.get("value", "value")
        ax_map.set(xlabel=scan_label, ylabel=n.get("by", "by"), title=ratio)
        ax_cut.set(xlabel=scan_label, ylabel=ratio, title=f"per {n.get('by', 'by')} bin")
        fig.tight_layout()
        self.figure = fig
        try:
            fig.canvas.draw_idle()
        except Exception:
            pass
        return fig


def binned_map(bins, by, edges, value, norm=None, min_shots=1, scan_label=None):
    """The BinnedMap of a counter's ``_ScanBins`` (see ``BsStreamCounter.binned_by``)."""
    edges = np.asarray(edges, dtype=float)
    if edges.ndim != 1 or len(edges) < 2 or np.any(np.diff(edges) <= 0):
        raise ValueError("edges: at least two increasing values")
    names = {"by": channel_name(bins.channels, by), "value": channel_name(bins.channels, value),
             "norm": channel_name(bins.channels, norm)}
    steps = sorted(bins.step_keys) if bins.step_keys else list(range(len(bins.scan._values)))
    n = len(edges) - 1
    vs, ws, cs = (np.zeros((len(steps), n)) for _ in range(3))
    for row, step in enumerate(steps):
        def shots(name):
            if name is None:
                return None
            # a copy under the channel's lock: shots may still be arriving
            lock = getattr(bins.channels[name]._dataManager, "_lock", None)
            if lock is None:
                return _by_pulse(list(bins.bin(name, step)), list(bins.eventids(name, step)))
            with lock:
                samples, ids = list(bins.bin(name, step)), list(bins.eventids(name, step))
            return _by_pulse(samples, ids)

        vs[row], ws[row], cs[row] = bin_step(shots(names["by"]), shots(names["value"]),
                                             shots(names["norm"]), edges)
    with np.errstate(invalid="ignore", divide="ignore"):
        values = vs / ws
    values[cs < max(1, min_shots)] = np.nan
    x = np.array([bins.step_values.get(s, s) for s in steps], dtype=float)
    labels = {k: v for k, v in names.items() if v}
    labels["scan"] = scan_label or getattr(bins.step_sources[0], "name", "step")
    return BinnedMap(x, edges, values, cs.astype(int), vs, ws, labels)
