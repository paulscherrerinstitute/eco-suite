# Where the JUNGFRAU live streams are (notes for finding the addresses)

Working notes for `jf.live` (`eco/detector/jungfrau_live.py`): what is known
about sf-daq's live streams, what is not, and how to find out on the
beamline. Status 2026-12; sources are the public repos
`paulscherrerinstitute/sf_daq_broker` and `paulscherrerinstitute/sf_daq_buffer`.

## What is known

| stream | who sends | socket | rate | who may connect | address from |
|---|---|---|---|---|---|
| **streamvis (single shot)** | sf-stream (`sf_daq_buffer/sf-stream/src/ZmqLiveSender.cpp`) | PUB, binds | metadata every pulse, images reduced (`streamvis_rate`, 1 image in N, random), the rest as empty buffers | anyone, any number (SUB) | `streamvis_stream` in `/gpfs/photonics/swissfel/buffer/config/<JF id>.json` |
| **live / DAP input** | sf-stream | PUSH, binds | every frame (`live_rate`) | **DAP only**: PUSH gives each frame to one receiver; a second consumer steals frames from DAP | `live_stream` in the same file. **never connect to it** |
| **DAP streamvis** | DAP workers / accumulator (`gitlab.psi.ch/sf-daq/dap`, not public) | ? (streamvis connects with SUB, so a PUB somewhere) | all frames DAP processed, images reduced again? | presumably anyone (SUB) | **unknown**, see below |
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
