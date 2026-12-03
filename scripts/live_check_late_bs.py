"""Live check of the late-bs-data binning and pipelined adaptive scans.

Run inside a bernina eco session (needs `scans` and a harmless adjustable in
the session's namespace; nothing moves with the default `dummy_adjustable`,
and no DAQ run is made: the scans get only the bs counter):

    %run scripts/live_check_late_bs.py --late <JUNGFRAU ROI CHANNEL> --i0 SAROP21-PBPS133:INTENSITY

    options: --adj NAME (default dummy_adjustable)  --pulses N (default 100)
             --steps N (default 5)  --points N (adaptive, default 12)
             --skip-adaptive

What it checks:
 1. delay   -- how late each channel arrives, as escape measures it.
 2. binning -- an ascan without the DAQ: every shot of every step has a
               pulse id inside that step's window, windows do not overlap,
               each step has about its pulses (a 50 Hz Jungfrau: half), and
               a step takes about pulses/100 Hz + delay.
 3. adaptive -- adaptive_scan with the late channel as feedback, "pipeline"
               against "wait": both finish with all points and their data,
               pipeline being faster. (The adjustable does not change the
               signal, so this checks the mechanics, not the steering.)
Prints PASS/FAIL per check and a summary to paste back.
"""

import argparse
import time

import numpy as np

from eco.detector.bs_counter import BsStreamCounter, _expected_delay

p = argparse.ArgumentParser()
p.add_argument("--late", help="the late channel (a Jungfrau ROI)")
p.add_argument("--i0", help="a prompt channel (e.g. SAROP21-PBPS133:INTENSITY)")
p.add_argument("--adj", default="dummy_adjustable")
p.add_argument("--pulses", type=int, default=100)
p.add_argument("--steps", type=int, default=5)
p.add_argument("--points", type=int, default=12)
p.add_argument("--skip-adaptive", action="store_true")
p.add_argument("--sim", type=float, metavar="DELAY", default=None,
               help="no beamline: simulated channels this late (s), to check this script itself")
args = p.parse_args()

if args.sim is not None:
    from eco.acquisition.scan import Scans
    from eco.devices_general.simulated_signals import SimulatedSignals

    _sim = SimulatedSignals(axis="ideal")
    _src = _sim.bs_source(delay=args.sim)
    args.late, args.i0 = _src.stream("SIM:PEAK"), _src.stream("SIM:I0")
    scans, adj = Scans(), _sim.peak.x
else:
    if not (args.late and args.i0):
        raise SystemExit("--late and --i0 are needed (or --sim DELAY)")
    try:
        _ns = get_ipython().user_ns  # noqa: F821 -- inside an IPython session
    except NameError:
        raise SystemExit("run this inside an eco session (%run scripts/live_check_late_bs.py ...)")
    scans = _ns["scans"]
    adj = eval(args.adj, _ns)
results = []


def report(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))


def step_table(ctr, pulses):
    """Check the bins of ctr's last scan; returns per-step rows."""
    bins = ctr.scan_bins()
    rows, ok_inside, ok_overlap = [], True, True
    windows = sorted((s, w) for s, w in bins.windows.items())
    for (s, (first, last)), nxt in zip(windows, windows[1:] + [(None, (None, None))]):
        if nxt[1][0] is not None and last is not None and last >= nxt[1][0]:
            ok_overlap = False
        counts = {}
        for name in bins.channels:
            ids = [i for i in bins.eventids(name, s) if i is not None]
            counts[name] = len(ids)
            outside = [i for i in ids if first is None or i < first or (last is not None and i > last)]
            if outside:
                ok_inside = False
                print(f"   step {s} {name}: {len(outside)} shots outside [{first}, {last}], e.g. {outside[:3]}")
        rows.append((s, first, last, counts))
    return rows, ok_inside, ok_overlap


# ---- 1 + 2: delay and binning ---------------------------------------------
print(f"\n== binning: ascan {args.adj}, {args.steps} steps x {args.pulses} pulses, no DAQ")
ctr = BsStreamCounter([args.late, args.i0], name="late_check", live_plot=False, store=False,
                      peak_analysis=False, timeout=30)
t0 = time.time()
scans.ascan(adj, 0, args.steps - 1, args.steps - 1, args.pulses, counters=[ctr],
            description="live check: late bs binning", return_at_end=False)
dt = time.time() - t0
bins = ctr.scan_bins()
delay = _expected_delay(bins)
spans = [w[1] - w[0] + 1 for w in bins.windows.values() if None not in w]
pulse_s = (float(np.median(spans)) if spans else args.pulses) / 100  # 100 Hz machine
print(f"   measured delay of the slowest channel: {delay:.2f} s; scan took {dt:.1f} s "
      f"({dt / args.steps:.1f} s per step, its pulses alone {pulse_s:.1f} s)")
rows, ok_inside, ok_overlap = step_table(ctr, args.pulses)
no_window = [s for s in range(args.steps) if s not in bins.windows]
for s, first, last, counts in rows:
    span = None if first is None or last is None else last - first + 1
    print(f"   step {s}: window [{first}, {last}] ({span} pulses)  shots: "
          + ", ".join(f"{n.split(':')[-1]}={c}" for n, c in counts.items()))
report("late channel is late (> 0.5 s)", delay > 0.5, f"{delay:.2f} s")
report("every step has a pulse-id window (step 0 too)", not no_window,
       f"without: steps {no_window}" if no_window else "")
report("every shot inside its step's window", ok_inside)
report("step windows do not overlap", ok_overlap)
low = [(s, n, c) for s, _, _, cs in rows for n, c in cs.items() if c < 0.4 * args.pulses]
report("each step has its shots (>= 40 % of pulses)", not low, f"short: {low}" if low else "")
report("step time ~ pulses + delay (not more than 2x)",
       dt / args.steps < 2 * (pulse_s + delay) + 2, f"{dt / args.steps:.1f} s per step")

# ---- 3: adaptive, pipeline vs wait ----------------------------------------
if not args.skip_adaptive:
    times = {}
    for mode in ("pipeline", "wait"):
        print(f"\n== adaptive_scan, late_feedback={mode!r}, {args.points} points")
        fb = BsStreamCounter([args.late, args.i0], name=f"late_check_{mode}", live_plot=False,
                             store=False, peak_analysis=False, timeout=30)
        t0 = time.time()
        s = scans.adaptive_scan([adj, 0, 10, 0.5], exposure_def=args.pulses, feedback=fb,
                                max_points=args.points, late_feedback=mode, plot=False,
                                counters=[fb], description=f"live check: adaptive {mode}",
                                return_at_end=False)
        times[mode] = time.time() - t0
        b = fb.scan_bins()
        n_steps = len(b.windows) if b is not None else 0
        pending = fb.pending_steps(s) if s is not None else []
        print(f"   {times[mode]:.1f} s, {n_steps} steps, still pending: {pending}")
        report(f"adaptive {mode}: all points done", n_steps >= args.points, f"{n_steps} steps")
        report(f"adaptive {mode}: no step left without its data", not pending)
    report("pipeline faster than wait", times["pipeline"] < times["wait"],
           f"pipeline {times['pipeline']:.0f} s, wait {times['wait']:.0f} s")

print("\n== summary (paste this back)")
for name, ok, detail in results:
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")
