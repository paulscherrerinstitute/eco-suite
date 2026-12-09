# Where the JUNGFRAU live streams are (notes for finding the addresses)

Working notes for `jf.live` (`eco/detector/jungfrau_live.py`): what is known
about sf-daq's live streams, what is not, and how to find out on the
beamline. Status 2026-12; sources are `sf-daq/sf_daq_broker`,
`sf-daq/sf_daq_buffer`, `sf-daq/dap` and `sf-daq/custom_dap_scripts` on
gitea.psi.ch, and `paulscherrerinstitute/streamvis`.

## What is known

| stream | who sends | socket | rate | who may connect | address from |
|---|---|---|---|---|---|
| **streamvis (single shot)** | sf-stream (`sf_daq_buffer/sf-stream/src/ZmqLiveSender.cpp`) | PUB, binds | every detector frame; images reduced only if `reduction_factor_streamvis` > 1 (1 in N, random, the rest 2x2 dummies). JF01 measured 2026-12-09: **unreduced, 50 Hz** (pulse id +2), 3 MB each, ~150 MB/s | anyone (SUB), but each subscriber costs the DAQ node (see below) | `streamvis_stream` in `/gpfs/photonics/swissfel/buffer/config/<JF id>.json` |
| **live / DAP input** | sf-stream | PUSH, binds | every frame (`live_rate`) | **DAP only**: PUSH gives each frame to one receiver; a second consumer steals frames from DAP | `live_stream` in the same file. **never connect to it** |
| **DAP streamvis** | DAP workers (`gitea.psi.ch/sf-daq/dap`, `dap/worker.py`) | each worker's PUB **connects** to the streamvis host, whose SUB binds | metadata of every processed frame; image only for hits, aggregates (`apply_aggregation`) and a random part of the rest (`--skip_frames`), else 2x2 dummies | **nobody else**: the only listening socket is streamvis' own SUB | not subscribable; streamvis host unknown |
| **DAP results to bs** | DAP accumulator (`dap/accumulator.py`) | bsread PUSH, binds | every processed frame, sorted by pulse id (1000-pulse window), only if `enable_bsread` in the DAP settings | one consumer (presumably the dispatcher) | channels `<JF id>:<result key>`, e.g. `JF01T03V01:roi_intensities` |
| streamvis web page | streamvis (bokeh) | http | | browser | broker `get_allowed_detectors` -> `visualisation_address` = `sf-daq-<daq>:<5000 + JF number>` (`sf_daq_broker/detector/utils.py::get_streamvis_address`), eco: `jf.get_vis_url()` |

Message format on both image streams (Array 1.0, `sf_daq_buffer/jf-assembler/README.md`):
part 1 JSON (`pulse_id`, `frame`, `is_good_frame`, `daq_rec`, `pedestal_file`,
`gain_file`, `detector_name`, `htype`, `type`, `shape`), part 2 raw image.
Images not sent on the reduced stream come as empty buffers (or 2x2 dummies,
which streamvis also skips). DAP adds its results to the metadata
(`roi_intensities`, `is_hit_frame`, `radint_I`, `laser_on`, ... as parsed by
`streamvis/jf_adapter.py::StatisticsHandler.parse`).

Older convention, **commented out** in `sf_daq_broker/detector/detector_config.py`,
but for the streamvis stream **still valid** (checked 2026-12-09 from outside
the DAQ nodes, by the ZMQ handshake alone: `sf-daq-12` has PUB sockets on
9001, 9003, 9004 -- Bernina's JF01, JF03, JF04 -- and 9002, 9006, 9012;
nothing answers on 9100-9115 of that interface). `jf.live` uses it when the
buffer config is not readable:

- streamvis stream: `tcp://<DAQ public IP>:<9000 + JF number>`
- live (DAP) stream: `tcp://<DAQ data IP>:<9100 + JF number>`

`DAQ_PUBLIC_IP` / `DAQ_DATA_IP` (also commented out, in `detector_consts.py`)
listed e.g. daq 3 -> 129.129.241.42 / 192.168.30.29. `DETECTOR_DAQ` there
(not commented) says which `sf-daq-<n>` serves which detector.

## Load on the DAQ node, and block subscriptions

The streamvis stream is a plain ZMQ PUB: no priorities, and the sender never
waits for a subscriber. Every subscriber gets its own send queue in sf-stream,
left at libzmq's default limit of 1000 messages (`ZmqLiveSender.cpp` has
`TODO: Set also LINGER and SNDHWM`). So a subscriber that keeps up costs the
DAQ node the full stream (~150 MB/s for JF01), and one that does not, e.g.
over an ssh tunnel (measured ~15-30 MB/s), lets up to ~1000 frames (~3 GB)
queue in sf-stream for it before frames are dropped. Streamvis' own 1 Hz is
only its browser refresh; its receiver takes every frame.

A PUB socket filters on the sending side by the prefix of the first message
part, and sf-stream's header starts with `{"frame":<frame_index>,`. A SUB that
subscribes to `{"frame":531265` therefore gets exactly frames 5312650-5312659
and nothing else leaves the DAQ node for it. Checked 2026-12-09 on JF01 through
the tunnel: four times in a row exactly 10 (and 100) consecutive frames,
nothing before or after; the frame index counts detector frames (+1 per frame,
pulse id +2 at 50 Hz).

`JFStreamReceiver` (and so `jf.live` and jfview) uses this by default:
`block=10, interval=1.0` takes 10 consecutive frames every second (30 MB/s
for 1.5M instead of 150), `block=1/100/1000` other sizes, `block=0` the full
stream. To learn the frame number and rate it subscribes to everything until
two frames came, then only to future blocks, predicted from the least delayed
recent frame (arrival times through a slow link lag by whatever queued in
front of a frame); two blocks in a row that never come (detector restarted,
counter reset) start this again. A stream whose header does not start with
`{"frame":` is refused in block mode rather than read in full.

## What jf.live does now

`jf.live.connect()` (source "single") reads `streamvis_stream` from the
buffer config file; a bind address (`tcp://*:port`) gets the host of
`jf.get_vis_url()` (`sf-daq-<daq>`). If that file is not readable it says
so and asks for `connect("tcp://host:port")`. Other streams are named once:
`jf.live.add_source("dap", "tcp://host:port")`, then `connect("dap")`; names
and addresses are stored in `reference_values/jf_live_<JF id>.json`.

## How to find the missing pieces on the beamline

1. The buffer config (confirms the "single" address and the rates):
   ```bash
   cat /gpfs/photonics/swissfel/buffer/config/JF07T32V02.json
   ```
2. What the broker returns (fields besides `visualisation_address`?):
   ```bash
   curl -s http://sf-daq:10002/get_allowed_detectors | python -m json.tool
   ```
3. How the streamvis instances were started: on the host in
   `jf.visulization_url` (and on the host of the DAP streamvis page):
   ```bash
   ps aux | grep [s]treamvis      # its --address is the stream, --port the page
   systemctl list-units | grep -i -e streamvis -e dap
   ```
   The `docker/streamvis.service` and `docker-compose.yml` in the streamvis
   repo show the usual way it is run.
4. The DAP configuration: `/gpfs/photonics/swissfel/buffer/dap/config/`
   (`pipeline_parameters.<JF id>.json` is DAP's processing settings, used by
   `jf.settings_dap`; look for other files there naming ports or
   "visualisation"/"accumulator"), and the dap repo on gitlab.psi.ch
   (`sf-daq/dap`: worker output / accumulator / streamvis ports).
5. Check an address without disturbing anything: a SUB socket is passive.
   ```python
   from eco.detector.jungfrau_live import JFStreamReceiver
   r = JFStreamReceiver("tcp://sf-daq-12:9007").start(); import time; time.sleep(3)
   print(r.state, r.n_received, r.latest(1)[0][0] if r.n_received else None); r.stop()
   ```
   Only do this with addresses believed to be PUB sockets; connecting a
   PULL to `live_stream` would take frames from DAP.

Once found, the rule belongs in `JungfrauLive.resolve()` (like "single"), so
that `connect("dap")` works for every detector without stored addresses.
