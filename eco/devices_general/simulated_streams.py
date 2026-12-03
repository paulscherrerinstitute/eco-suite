"""Simulated beam-synchronous (bs) channels for ``escape.stream``, with data
that arrive late: a stand-in for the dispatcher when testing live-stream
code -- ``BsStreamCounter``, adaptive scans steered by bs data, stream plots
-- without a beamline, bsread or a network.

At SwissFEL a Jungfrau ROI channel reaches the dispatcher ~10-12 s after its
pulse, while BPMs and diodes arrive within a fraction of a second. escape's
``DataHubEventHandler`` then splits the channels into *delay groups*, one
dispatcher connection each: a prompt group's events are dispatched at once,
a late group's events come ``delay`` s later and also carry the prompt
channels' values of the same pulse (so ``jf / i0`` works). ``SimBsSource``
does the same, in-process:

    from eco.devices_general.simulated_streams import SimBsSource

    src = SimBsSource({"SIM:I0": sim.beam.i0, "SIM:JF_ROI": sim.peak.signal},
                      delay={"SIM:JF_ROI": 10.0})
    jf = src.stream("SIM:JF_ROI")                 # an escape.stream.Stream
    jf_norm = jf / src.stream("SIM:I0")          # late too, i0 of the same pulse
    counter = BsStreamCounter(jf_norm)            # or feedback= of an adaptive scan

``sim.bs_source()`` (``SimulatedSignals.bs_source``) builds one with every
simulated signal as a late "Jungfrau" channel (default 10 s) and ``i0`` as a
prompt one. ``delay=0`` gives prompt data everywhere.

What is simulated
-----------------
- Pulses at ``rate`` (100 Hz) with SwissFEL-like pulse ids
  (``int(time * rate)``). Each channel's value is computed when its pulse
  happens, from the simulated detector at that moment (``SimDetector.at_ticks``:
  the axes' physical positions, beam fluctuation, noise), so a late value
  describes the moment of its pulse, not the moment it arrives.
- Per channel a ``delay`` (s) and a ``delay_jitter`` (rms, s; the order of
  pulses within a group is kept, as the dispatcher keeps it).
- ``every`` (per channel): data on every n-th pulse only (a Jungfrau at
  50 Hz with the machine at 100 Hz: ``every=2``).
- The escape handler interface of a grouped dispatcher connection:
  ``group_of``, ``groups``, ``group_version``, ``expected_delay``, events with
  ``group``, so escape and ``BsStreamCounter`` see what they would see at the
  beamline.

Not simulated: the dispatcher measuring and *learning* the delay (here the
groups are known from the start), dropped pulses, restarts.
"""

import math
import random
import threading
import time
from collections import deque

import numpy as np

__all__ = ["SimBsSource", "JUNGFRAU_DELAY"]

#: Typical delay (s) of a Jungfrau ROI channel at the dispatcher.
JUNGFRAU_DELAY = 10.0

# pulses kept for the late groups beyond their delay (s)
_RETENTION_MARGIN = 5.0
# a consumer this far behind (s) skips ahead instead of replaying the past
_MAX_CATCH_UP = 2.0


class _NullEvent:
    group = 0

    def getFromSource(self, source):  # noqa: N802
        return None

    def getEventId(self):  # noqa: N802
        return None

    def get_channel_names(self):  # noqa: N802
        return []


class _SimEvent:
    """One pulse as one delay group delivers it (escape's event interface)."""

    def __init__(self, pulse_id, t, values, group):
        self.pulse_id = pulse_id
        self.t = t
        self.values = values
        self.group = group

    def getFromSource(self, source):  # noqa: N802
        if source == "pulse_id":
            return self.pulse_id
        if source == "lab_time":
            return self.t
        return self.values.get(source)

    def getEventId(self):  # noqa: N802
        return self.pulse_id

    def get_channel_names(self):  # noqa: N802
        return list(self.values)


def _reader(source):
    """value(pulse_id, rate) for a SimDetector (its shot at that pulse), a
    callable f(t) of the pulse time, or a constant."""
    if hasattr(source, "at_ticks") and hasattr(source, "update_rate"):

        def read(pulse_id, rate):
            det_rate = float(source.update_rate.get_current_value())
            tick = math.floor(pulse_id / rate * det_rate)
            return float(source.at_ticks(np.array([tick]))[0])

        return read
    if callable(source):
        return lambda pulse_id, rate: source(pulse_id / rate)
    return lambda pulse_id, rate: source


class SimBsSource:
    """Simulated dispatcher for escape: channels -> values per pulse, each
    delivered ``delay`` s after its pulse (see the module docstring).

    channels : dict
        channel name -> a ``SimDetector`` (its shot at each pulse), a
        callable ``f(t)`` of the pulse time (s since the epoch), or a
        constant.
    delay : float or dict, default 0
        seconds from pulse to arrival, for all channels or per channel
        (missing ones are prompt). Change it with ``set_delay``.
    delay_jitter : float or dict, default 0
        rms of the arrival time around ``delay`` (s).
    every : int or dict, default 1
        data on every n-th pulse only.
    rate : float, default 100
        pulses per second.
    """

    _needs_restart_on_register = False  # every channel is always produced

    def __init__(self, channels, delay=0.0, delay_jitter=0.0, every=1, rate=100.0, seed=0):
        self.channels = {name: _reader(src) for name, src in channels.items()}
        self.rate = float(rate)
        self._per_channel = {
            "delay": self._expand(delay, 0.0),
            "delay_jitter": self._expand(delay_jitter, 0.0),
            "every": self._expand(every, 1),
        }
        self._rng = random.Random(seed)
        self._lock = threading.Lock()
        self.source_ids = []
        self.group_version = 0
        self._worker = None
        self._contexts = []
        self._regroup()

    def _expand(self, value, default):
        if isinstance(value, dict):
            unknown = set(value) - set(self.channels)
            if unknown:
                raise KeyError(f"not channels of this source: {sorted(unknown)}")
            return {c: value.get(c, default) for c in self.channels}
        return {c: value for c in self.channels}

    # -- delay groups (escape's grouped-dispatcher interface) ----------------
    def _regroup(self):
        delays = sorted({float(d) for d in self._per_channel["delay"].values()} | {0.0})
        with self._lock:
            self._delays = delays
            self._group_of = {c: delays.index(float(d)) for c, d in self._per_channel["delay"].items()}
            self.group_version += 1

    def set_delay(self, delay=None, delay_jitter=None):
        """Change the delay (and jitter) of all channels or, with a dict,
        of some of them. Takes effect for pulses from now on."""
        for key, value in (("delay", delay), ("delay_jitter", delay_jitter)):
            if value is None:
                continue
            if isinstance(value, dict):
                self._expand(value, None)  # unknown channels raise
                self._per_channel[key].update(value)
            else:
                self._per_channel[key] = {c: value for c in self.channels}
        self._regroup()

    @property
    def delay(self):
        return dict(self._per_channel["delay"])

    def group_of(self, channel):
        return self._group_of.get(channel, 0)

    @property
    def groups(self):
        """[(channels, delay_s), ...], shortest delay first."""
        out = []
        for i, d in enumerate(self._delays):
            chs = [c for c, g in self._group_of.items() if g == i]
            if chs:
                out.append((chs, d))
        return out

    def expected_delay(self, channels):
        return max((float(self._per_channel["delay"].get(c, 0.0)) for c in channels), default=0.0)

    # -- escape EventHandler interface ---------------------------------------
    def clone(self):
        return self  # one simulated dispatcher; a restart reconnects to it

    def register_source(self, source_id):
        if source_id not in self.source_ids:
            self.source_ids.append(source_id)

    def remove_source(self, source_id):
        try:
            self.source_ids.remove(source_id)
        except ValueError:
            pass

    def get_all_source_ids(self):
        return list(self.channels)

    def context_manager(self):
        return _SimContext(self)

    create_event_generator = None

    # -- convenience ---------------------------------------------------------
    def event_worker(self):
        """The escape ``EventWorker`` reading this source (one per source,
        not the session's default worker)."""
        if self._worker is None:
            from escape.stream.escape_stream import EventWorker

            self._worker = EventWorker(self, make_default=False)
        return self._worker

    def stream(self, channel):
        """An ``escape.stream.Stream`` of *channel* on this source's worker."""
        from escape import stream as escape_stream

        if channel not in self.channels:
            raise KeyError(f"{channel!r} is not a channel of this source: {sorted(self.channels)}")
        return escape_stream.Stream(channel, self.event_worker())

    def stop(self):
        if self._worker is not None:
            try:
                self._worker.stopEventLoop()
            except Exception:
                pass

    def pulse_id_now(self):
        return int(time.time() * self.rate)


class _SimContext:
    """A connection: produces the pulses as time passes and hands out each
    group's events when they are due, the prompt ones first."""

    def __init__(self, source):
        self.s = source
        self._next_pulse = None
        self._queues = []  # per group: deque of (due, pulse_id, t, values)
        self._last_due = []

    def __enter__(self):
        self._next_pulse = self.s.pulse_id_now()
        return self

    def __exit__(self, *_):
        return False

    def _produce(self, now):
        s = self.s
        newest = int(now * s.rate)
        if newest - self._next_pulse > _MAX_CATCH_UP * s.rate:
            self._next_pulse = newest - int(_MAX_CATCH_UP * s.rate)
        n_groups = len(s._delays)
        while len(self._queues) < n_groups:
            self._queues.append(deque())
            self._last_due.append(0.0)
        delay = s._per_channel["delay"]
        jitter = s._per_channel["delay_jitter"]
        every = s._per_channel["every"]
        while self._next_pulse <= newest:
            pid = self._next_pulse
            self._next_pulse += 1
            t = pid / s.rate
            values = {}
            for c, read in s.channels.items():
                n = int(every[c]) or 1
                values[c] = read(pid, s.rate) if pid % n == 0 else None
            # every group gets the pulse: its own channels, plus the values of
            # the groups before it (the dispatcher's prompt-value cache)
            for g in range(n_groups):
                chs = [c for c in s.channels if s.group_of(c) <= g]
                own = [c for c in chs if s.group_of(c) == g]
                if not own or all(values[c] is None for c in own):
                    continue
                d = max(float(delay[c]) for c in own)
                j = max(float(jitter[c]) for c in own)
                due = t + d + (s._rng.gauss(0.0, j) if j else 0.0)
                due = max(due, self._last_due[g])  # the order within a group is kept
                self._last_due[g] = due
                self._queues[g].append((due, pid, t, {c: values[c] for c in chs}))
        # retention: a late group keeps at most its delay plus a margin
        for g, q in enumerate(self._queues):
            horizon = now - (s._delays[g] if g < len(s._delays) else 0) - _RETENTION_MARGIN - _MAX_CATCH_UP
            while q and q[0][2] < horizon:
                q.popleft()

    def get_event(self):
        now = time.time()
        self._produce(now)
        for g, q in enumerate(self._queues):
            if q and q[0][0] <= now:
                _due, pid, t, values = q.popleft()
                return _SimEvent(pid, t, values, g)
        waits = [q[0][0] - now for q in self._queues if q]
        next_pulse = (self._next_pulse / self.s.rate) - now
        time.sleep(max(0.0, min(waits + [next_pulse, 0.05])))
        return _NullEvent()
