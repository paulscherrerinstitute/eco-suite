# What's new

What changed in eco recently, newest first, with what to watch out for when
you update. For one feature at a time, with the main call, see
{doc}`did_you_know/index`, or `features()` in a session.

## Updating a checkout

```bash
git pull                       # in your checkout
pip install -e . --no-deps     # only for a pip-installed checkout; see the new dependencies below
```

```{admonition} Upgrade notes for 25 October to 6 November 2026
:class: important

*New dependencies*

- **New dependency: `hklforge`** (core, for `recspace`). It is in the
  Bernina Python environments; a separate installation needs
  `pip install hklforge`.
- **New optional extra `eco-suite[web]`** (tornado) for `eco web`. Without
  it everything else works.
- **Adaptive scans need escape-fel 0.2.17 or newer.** Nothing else changes
  with an older escape.
- **`run_status.table()` needs `pyarrow`.** It is in the Bernina Python
  environments. The run table is cached per pgroup in
  `res/run_data/run_table/<pgroup>_runs.parquet` (about 30 MB, group
  writable); the runs' `status.json` files stay the original record.

*Scans*

- **`N_pulses` is now the exposure of the first counter.** The other
  counters of a scan follow its window (same pulses, same time) instead of
  each acquiring `N_pulses` on their own. With the default counters (the DAQ
  alone) nothing changes. See {doc}`scanning`.
- **The scans' exposure argument is called `exposure_def`.** `N_pulses=`
  still works; giving both with different values is an error.
- **A bs-stream counter bins only during its scans.** Before, it kept binning
  every shot between scans. Its per-scan data now live on the scan, so one
  counter can serve concurrent scans. It keeps only the shots the step was
  reduced from, up to 1 000 000 per step (escape's default was 1000).
- **Two counters of one scan keep their data apart.** The scan's `monitors`,
  `monitor_scan_arrays`, `fig`, ... show the first one's; a second one plots
  and stores separately.
- **Scan info gains `mesh_specs`** in `scan_parameters` and `mesh_index` in
  every step's info, next to `grid_specs`, which is unchanged.
- **The DAQ's logbook post of a run is one line**: `Run 1234: <your
  description> — ascan: xrd.x 0→1 mm (11 pts)`, the scan's title made by
  `eco.acquisition.scan_title`. The status table is attached as
  `run1234_status.html`, which the SciLog viewer opens on click and SciLog
  shows as a link; the status JSON is attached as before.
  `status_to_elog(attach_display="file")` does the same for any assembly;
  the attached page also has the full status as a tree that opens on click.
- **Plots in the logbook can be zoomed**: a counter's end-of-scan post has
  its plot as PNG and as an interactive page (`<name>.html`, next to the data
  file), opened on click in the SciLog viewer. Any figure:
  `status_to_elog(figures=[fig])` or `eco.utilities.elog_html`. See
  {doc}`elog_run_posts`.

*Diffraction (`recspace`)*

- **`recspace` works in the SwissFEL/Bernina frame** (z+ along the beam, y+
  up). Crystals stored before are turned once when they are first loaded, and
  directions are given as the crystal lies with all angles at 0. `diffcalc`
  is not affected.
- **`recspace`: a crystal's surface normal is set on its own**
  (`set_surface_normal`), no longer taken from the orientations. A new
  crystal has none until it is set, and a mode that needs it says so;
  imported diffcalc crystals keep the one diffcalc used.

*Motors*

- **Status of PowerBrick motors** gains a `cnf_pb` entry, read only when
  shown; motors behind sf-gw show a 🔑 key instead.
- **SmarAct `home()` and `calibrate_sensor()` wait** until the action has
  started and finished, with a timeout; before, `home()` on an already
  homed stage returned at once.

*`%ei`*

- **`%ei` indexes SciLog and the machine elog before its first question**:
  about 20 s and 30 s, once per account; the index in `~/.eco` grows by about
  50 MB. `"scilog_default": null` and `"elog_logbooks": []` in
  `~/.eco/ei.json` switch them off.
- **The `%ei` index moves off network shares.** Where `~/.eco` is one, as on
  gac-bernina, the index is kept in `~/.cache/eco` (copied over once);
  `$ECO_INDEX_DIR` sets it explicitly.
- **`%ei` checks the code of its answers**, and asks the model again when
  something does not fit, so such an answer takes a second model call.
  `"check_code": false` in `~/.eco/ei.json` switches it off.
```


## December 2026

- **`%ei`'s default model is now Qwen4-35B.** ai.psi.ch no longer offers
  Qwen3.8-27B, so every question failed with "Model not found". A
  `~/.eco/ei.json` that still holds the old model as written by an older eco
  follows the new default; one where you chose another model keeps it.
- **`%ei --mine-howtos` finds howto material in the logbooks.** It scores
  elog entries, SciLog posts and notes for procedures, has the model draft a
  howto from the best ones, and opens a checkbox review (Qt dialog,
  notebook widgets or the terminal). Accepted drafts become a dated howto
  index `%ei` uses at once, and Markdown for the howto documents.
  {doc}`ask_eco` (Finding howtos in the logbooks).
- **`%ei` reads the Bernina elog, and knows which beamtime an entry is
  from.** The Bernina logbook on elog-gfa (the beamtimes before SciLog) is
  now read with the machine's logbooks. A private table of entry numbers
  per experiment adds `[experiment (pgroup)]` to each entry, so a question
  naming the pgroup finds that beamtime's elog entries too. A
  `~/.eco/ei.json` that still lists only the two machine logbooks as written
  by an older eco follows the new default; one you edited stays as it is.
  {doc}`ask_eco` (The machine's elog).
- **`%ei` reads dated howtos.** Procedures from shared documents, from a
  separate index in which every section carries the date it was written
  and last changed (paragraphs their own dates). Newer sections rank
  first, every citation shows the dates, and the model follows the newer
  of two that disagree and calls old ones "may be outdated". Switch with
  `%ei --howtos on|off`; nothing changes where no index file exists.
  {doc}`ask_eco` (Dated howtos) describes the file, for anyone producing one.
- **Docs and docstrings can tell `%ei` which way is the right one.** One
  line marks a doc section or a docstring: `ei: preferred` ranks it first
  and tells the model it is the maintainers' way, `ei: legacy -- use X`
  ranks it last and makes the model offer X instead, and `ei: skip` keeps
  it out of the index. The model now weighs its sources in a stated order:
  guides, preferred docs, docs, API, examples, then commands and logbooks
  (for detail only). For anyone writing eco or escape: {doc}`ei_hosts`.
- **escape describes itself to `%ei`**, with two guides of its own
  (analysing a recorded run, live streams) and its own paragraph in the
  model's instructions. eco's part (the Namespace, storage, the elog
  rules) moved into one class, `eco.ei_eco.EcoHost`; any installed package
  can add its part the same way (entry-point group `expi.hosts`). Needs an
  escape-fel release with `escape.ei_host` for the escape part; until then
  escape is searched as before.
- **`%ei` keeps its index up to date in the background** (every five
  minutes once it exists), so questions no longer wait for an index
  update. `"background_refresh": false` or `ECO_EI_BACKGROUND=0` turns it
  off ({doc}`ask_eco`, "What is searched").
- **`%ei listen` asks by voice**, transcribed on this machine with a local
  Whisper model; `%ei listen -e` lets you correct the text first, and
  `%ei listen FILE.wav` reads a recording. Needs
  `pip install "eco-suite[voice]"` ({doc}`ask_eco`, "Asking by voice").
- **`%ei` puts documentation first**: docs come before commands and
  logbook posts in what the model reads, and a doc wins a tie in the
  search.

- **`%ei` logs the answers it could not give well**, with the model's own
  view of what was missing (a function, doc, guide, lookup, model), for
  eco's maintainers: `%ei --gaps`; `%ei --flag [note]` adds the last
  answer. A weak answer costs one more model call, in the background
  ({doc}`ask_eco`, "the gap log").
- **Scans can bin each step's shots by a second channel, live**: a
  rocking curve per beam-pointing bin with
  `BsStreamCounter([roi, i0, xpos], bin_by=dict(by=xpos, edges=..., value=roi, norm=i0))`,
  redrawn after every step; `counter.binned_by(...)` returns the map
  (ratio of sums per step and bin). See {doc}`scanning`.
- **`%ei` asks back before answering a question with several tasks in
  it** ("scan ... against ... and bin"): it reads the question first,
  asks what only you can say (which angle, which ROI) with a default you
  take with Enter, states what it assumes, and logs points the guides
  should settle (`%ei --guidelines`). Such questions take one more model
  call; `%ei -d` or `"ask_back": false` answers directly as before
  ({doc}`ask_eco`, "Asking back before answering").
- **Scans with late bs data (Jungfrau ROI) get the right values.** A
  `BsStreamCounter` now puts each shot into the step of its pulse id. A
  channel ~10 s late used to give each step of a scan without the DAQ the
  shots of the steps before it. Scans with the DAQ were not affected. A step
  now waits for its late shots.
- **Adaptive scans don't wait for late feedback**
  (`late_feedback="pipeline"`, default): the scan moves on, and each point
  joins the strategy when its data are in ({doc}`adaptive_scans`, "Late
  feedback").
- **Simulated late bs channels**: `sim.bs_source(delay=10)`, for testing
  without a beamline ({doc}`simulated_targets`).
- **The DAQ's switches are shared settings, shown by `daq`.** Status server
  use, scan monitoring, write mode, speaking the run number, sounds, the
  parse-cache warmer, timeouts: `daq.config.<name>`, kept in
  `eco_cnf_bernina/configuration/daq_config.json` and the same in every
  session. `daq` also shows the pgroup, the last run number, the status
  server and its health, and the detector rate. **Watch out:**
  `daq.speak_run_number = True` (the old names still work) now changes it for
  every session, and `ECO_STATUS_SERVER=off`, `ECO_SCAN_MONITORING` and
  `ECO_STATUS_SERVER_WRITE_MODE` no longer decide; a session warns when they
  disagree with the shared setting.

## 22 November 2026

- **Camera viewers do their image work in a helper process.** Averaging,
  background, contrast, colormap and histogram ran on the session's main
  thread before, 30–150 ms per frame for the larger Bernina cameras; now
  the viewer only draws a finished picture (5–7 ms). Nothing changes in
  use; `cam.widget(process=False)` or `ECO_CAMERA_PROCESS=0` keep the old
  way, and the viewer falls back to it by itself if the helper can't run
  ({doc}`live_gui`).
- **Profile and Fit in the camera viewer**, as in pshell's screen panel:
  the projections, the Gaussian fits (the camera server's own, a local one
  of what is shown, or pshell's "good region" fit), and the numbers, also
  as `viewer.fit`, `viewer.readout("fit_x_mean")` and escape Streams
  (`viewer.streams("fit_x_mean")`) ({doc}`live_gui`).

## 17 November 2026

- **The SciLog viewer is a package of its own now, `scilog-viewer`**
  ([github.com/swissfel/scilog-viewer](https://github.com/swissfel/scilog-viewer),
  on PyPI). `scilog.viewer()` and `python -m eco.scilog_app` start it with
  eco's parts (the beamline account, `~/.eco/scilog_token`,
  `~/.eco/scilog_app.json`), so nothing changes in use; eco no longer has a
  copy of its own. *Needs* `pip install scilog-viewer` (or the extra
  `eco-suite[scilog]`); without it `scilog.viewer()` says so. Every
  release of the viewer is usable from eco at once: `pip install -U
  scilog-viewer`.

## 13 November 2026

- `%ei` lets the model look things up while it answers by default (what
  `-t` did); `%ei -q QUESTION` gives one quick answer without lookups, and
  `"tools": false` in `~/.eco/ei.json` brings the old default back.
- `%ei` with glow: the first Ctrl-C while the answer is written shows it as
  it comes, the second stops it ({doc}`ask_eco`).

## 10 November 2026

- SciLog viewer: a **Read SciLog as …** window chooses whose access it uses:
  the beamline account (which may now write, labelled as such), your kept
  token, or your own token lent for at most 8 hours (on gac-bernina only in
  memory, never on disk). On gac-bernina it asks first. Also comments,
  replies, post info and the logbook's tasks ({doc}`scilog_viewer`).
- `scilog` no longer fails with "jwt expired" once the beamline account's
  14-day token runs out: it logs in again.
- eco desktop builds small GUIs without code ({doc}`simple_gui`):
  **⋯ → Add indicator** now docks the gadget in the desktop window, not in a
  separate dashboard. The workspace and **Save Startup Script...** keep
  gadgets, sub-device grids, strip charts and Designer panels
  (**Tools → Edit Gadgets in Qt Designer...** / **Load Designer Panel**).
  The script runs the Python and checkout that wrote it, so it works without
  `eco` on PATH. Two fixes: a widget closed before saving no longer comes
  back, and the saved panel sizes are restored, not reset to a grid.
- The SciLog viewer moved from `eco.start_scilog()` (removed) to
  `scilog.viewer()`, which opens the pgroup's logbook; `scilog.widget()`
  does the same, and `scilog.viewer.stop()` / `.log()` end it or show its
  output. Outside the namespace: `from eco.scilog_app import start`; the
  package is imported only when used ({doc}`scilog_viewer`).

## 9 November 2026

- `%ei -t`: the model may look things up while it answers (search,
  describe an object, check its own code, storage), up to five times, all
  read-only ({doc}`ask_eco`).
- `%ei --check-logs`: code in the logbooks that does not fit eco today
  (129 kinds in Bernina's logbooks, most of them renamed laser
  components). Such posts reach the model with a warning not to copy them.
- `%ei` gives the model short guides for scans, motors, the DAQ and the
  logbooks (`eco/ei_packs/`); a test keeps their code current.
- `%storage hexapod`: where things are kept, from the beamline's storage
  spreadsheet ({doc}`storage`).
- `features()` and `eco.tip()` show the tips again in the eco installed into
  the Python environment; it has no `docs/` folder and found none.
- The SciLog viewer writes: new posts and edits in a CKEditor dialog,
  images uploaded at once and kept at a fixed pixel size, drafts kept in
  the browser, heading levels changed from the outline, views (mine, by
  tag) and links to a single post ({doc}`scilog_viewer`). Writing is on
  only for the logbooks listed in `~/.eco/scilog_app.json`.

## 8 November 2026

- `eco.start_scilog()`: SciLog in the browser, one logbook as a flow of
  days with an outline, typo-tolerant search with previews, images at their
  set size and interactive plots inline ({doc}`scilog_viewer`).

## 5 and 6 November 2026

**Asking eco (`%ei`)** — {doc}`ask_eco`

- The code in an answer is checked against eco's source and the session
  (attributes, keywords, imports). If it does not fit, the model corrects
  it once, and what still does not fit is marked **Not verified**.
- `%ei -b`: the answer as a page in the browser. Each SciLog source is
  shown as in SciLog, with images and tables, between its neighbouring
  posts; citations link to it.
- Answers are rendered with glow in a terminal where it is installed (on
  the consoles it is): headings, lists and highlighted code.
- The wait display starts the moment you ask and names the step; an
  animation now comes with 40 % of the questions.
- Without a model key, `%ei` shows how to search and asks before the long
  first indexing. `%ei --rebuild` builds the index from scratch.

**Motors** — {doc}`smaract`

- SmarAct stages: `startup_stage()` (sensor type, frequency, calibration,
  homing) and `smaract_usd.startup([...])` for several stages at once;
  `diagnose()` finds why channels don't respond, without moving anything.

## 3 and 4 November 2026

**Runs** — {doc}`run_history`

- `run_status.table()` and `.plot()`: any device's values over all runs of a
  beamtime, from the status every run stores.

**Diffraction** — {doc}`recspace`, {doc}`recspace_crystals`

- The reflections browser filters solutions by min/max per angle, loads
  stored setups, and simulates any six angles: which hkl is in the Bragg
  condition there, and the nearest reflection.
- Its 3D view has detector presets (JF01T03, JF07T32), Brillouin zones, the
  real-space cell, and everything the detector sees.
- The surface normal is a property of the crystal (`set_surface_normal`).
- A reference for setting up crystals: hexagonal cells, reciprocal
  directions, forbidden reflections, a thin film.

**Motors** — {doc}`powerbrick_parameters`

- `motor.identify()` on any motor record: controller, drive model, encoder
  and what homing does there, read from the IOC and the drive.
- `motor.controller` on every motor record: `.type`, `.link`, `.homing`,
  looked up only when asked, never during scans.

## 2 November 2026

**Asking eco (`%ei`)** — {doc}`ask_eco`

- The machine's elog: SwissFEL commissioning and Diagnostics are searched,
  and questions about a time span ("what happened since yesterday?") get that
  span's logbook entries in order.
- SciLog is searched by default: Bernina's logbooks, as you with a personal
  token or as the beamline account, only what that account can read now.
- Every answer lists its sources with their locations, clickable in the
  terminal; `%ei --open N` shows one in its context.
- Better ranking: items containing more of the question come first.
- A spinner while the model thinks, and now and then a small animation instead.

**Scans** — {doc}`scanning`, {doc}`adaptive_scans`

- Adaptive scans: `scans.adaptive_scan(...)` chooses the next points from
  the live data.
- Every scan shows where its time goes (acquire, move, settle, callbacks).
- Detectors as counters: `counters=[daq, mon_opt.intensity, diode]`.
- The first counter sets the exposure (`exposure_def`); the others follow its
  window, or acquire on their own with `counter_options`.
- `scans.append_counter()`: a live counter in every scan, next to the DAQ.
- Every scan records its mesh, the point each step measured
  ({doc}`multidim_scan_data`).
- Simulated scan targets: `sim`, with realistic motor and detector behaviour
  ({doc}`simulated_targets`).

**eco web** — {doc}`web_app`

- A front-end for phones and tablets: `eco web -s bernina`,
  `eco.start_web()`. Motor records with jog, task queues with progress and
  controls, and the live view of the PTZ cameras.

**Motors and diffractometers**

- PowerBrick parameters (`cnf_pb`) on every PowerBrick-driven motor record
  of mono, mirrors, slits, KB and spectrometer; controllers behind sf-gw open
  with your own login ({doc}`powerbrick_parameters`).
- `xrd.module_ioc` / `gps.module_ioc` load the Kappa or SampleStage onto the
  module PowerBrick ({doc}`powerbrick_parameters`).
- `recspace`: the Bernina frame, crystal setup by directions at all angles 0,
  and `set_constraints()` with the stored Bernina setups ({doc}`recspace`).

## 30 and 31 October 2026

- `%ei`, ask eco: answers from the docs, eco's API, the command history,
  escape and your namespace; works without a model key as a search; notes
  from photos, PDFs and a webcam ({doc}`ask_eco`).
- `recspace`, the hklforge-based successor of the `diffcalc` objects, runs
  alongside them ({doc}`recspace`).
- Property grids: the setpoint next to the readback, and a **⋯** menu on
  every row with strip charts, archiver history, gadgets, memories and
  details ({doc}`widget_views`).
- Scan launcher: `scans.launcher()`, also **Tools → Scan Launcher** in eco
  desktop ({doc}`queues`).
- Log viewer: opens at once also on long histories (last 30 days by
  default), in its own process from eco desktop ({doc}`command_history`).
- eco desktop no longer crashes when its window is destroyed.

## 25 October 2026

- Qt windows stay live while a command runs: camera viewers, plots and eco
  desktop keep updating during `umv`, scans and `sleep` ({doc}`live_gui`).
- Named task queues and the `%queue` magic, with every task test-run when
  it is queued ({doc}`queues`).
- Property grids never block: moves and reads run off the GUI thread
  ({doc}`widget_views`).
- `features()` and `docs()` in the session; "Did you know?" tips.
- Archiver: long time ranges are binned on the server (`max_bins`).
- Stream plots open in named windows that refresh in place.

```{admonition} Did you know?
:class: tip

`features()` opens a small window with a random tip like the ones linked
above, and **Next** gives another. Without a display it prints one.
```
