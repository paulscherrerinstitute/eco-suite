---
title: EOS waveform scans, THz spectrum and the double pump pulse
words: [eos, waveform, spectrum, spectral, delay_eos, block_800nm, double, pulse, pulses, subpulse, focus, waist, defocus, survey, ascan, timing]
---
- A waveform is a delay scan with the three EOS channels as counters (no
  DAQ; one `.esc.h5` per channel in `<pgroup>/res/run_data/tmp/`, shots per
  step and the delay values inside):
  `E = [t.eos.diode1, t.eos.diode2, t.eos.weighted_diff]`,
  `w.scans.ascan(las.delay_eos, start, end, N_intervals, exposure_def=50, counters=E, return_at_end=True)`.
- Survey first, then the fine scan: the waveform (THC, 2026-12-05) has
  signal from about -4 to +16 ps around the main peak (delay_eos ~0), with an
  echo at +8..+10 ps. Survey -15..+25 ps, 0.2 ps, 50 shots (~5 min); full
  scan -5..+17 ps, 50 fs, 50 shots (441 points, ~11 min, error ~0.04 per
  point on a peak of ~68; 200 shots give 0.02 -- more than needed). Moving
  the optics shifts the timing (path length): widen the range then.
- weighted_diff = 100 (d1 - d2)/(d1 + d2) (balanced detection; d1 + d2 stays
  constant ~4780). Spectrum: peak 0.45 THz, centroid ~0.5 THz, content to
  ~2 THz. Analyse with a Tukey window, not Hann -- the pulse is not in the
  middle of the scan.
- Double pump pulse: `tia.block_800nm` 0 = pulse A only, -90 = B only, -50 =
  A and B. Check it before optimising: an optimum found with one pulse is not
  the one for both. Measured: at A's optimum A 67.9, B 63.1, A+B only 68.9
  (the fields do not add: weak features ~0.7 of A + B, the main peak ~0.5);
  B arrives ~50 fs before A; B's own optimum differs from A's in the
  pointing (rz +0.10, inc_rz +0.17) and gains 2 %; A+B's own optimum is
  further away (path length: delay +0.25 ps, z +0.1 mm, inc_x +0.1 mm;
  pointing: rx -0.53, rz -0.43, inc_rz +0.34) and gains 4 % (peak 71.3,
  peak-to-peak +7 %). Re-optimise with the stored 10D model for each
  configuration (`prior=` the 10D file, ~70-80 points).
- To compare configurations, the same full scan at each and the peak, the
  peak-to-peak and the spectrum; the optimiser's signal is one delay only.
