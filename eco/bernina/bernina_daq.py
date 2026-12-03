import os

from eco.bernina.bernina import namespace
from eco.utilities.config import NamespaceComponent
from eco import bernina


namespace.append_obj(
    "AdjustableFS",
    # "/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/config_JFs.json",
    "/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/config_JFs.json",
    module_name="eco.elements.adjustable",
    lazy=True,
    name="config_JFs",
)




### channelsfor daq ###
namespace.append_obj(
    "AdjustableFS",
    "/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/channels_JF.json",
    module_name="eco.elements.adjustable",
    lazy=True,
    name="channels_JF",
)
namespace.append_obj(
    "AdjustableFS",
    "/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/channels_BS.json",
    module_name="eco.elements.adjustable",
    lazy=True,
    name="channels_BS",
)
namespace.append_obj(
    "AdjustableFS",
    "/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/channels_BSCAM.json",
    module_name="eco.elements.adjustable",
    lazy=True,
    name="channels_BSCAM",
)
namespace.append_obj(
    "AdjustableFS",
    "/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/channels_CA.json",
    module_name="eco.elements.adjustable",
    lazy=True,
    name="channels_CA",
)

namespace.append_obj(
    "CheckerBS",
    module_name="eco.acquisition.checkers",
    bs_channel="SAROP21-PBPS133:INTENSITY",
    thresholds=[0.2, 10],
    required_fraction=0.6,
    filepath_thresholds="/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/default_checker_thresholds.json",
    filepath_fraction="/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/default_checker_thresholds_fraction.json",
    lazy=True,
    name="checker",
)

# Take run status from a long-running eco.status_server process instead of
# initializing and reading *this* session's namespace at every scan start
# (see eco/status_server/README.md). On by default, pointed at the server
# below - Daq.use_status_server() re-checks /health before every scan and
# falls back to the old local behaviour (with a printed warning) if it is
# unreachable, still initializing, or older than status_server_max_age, so a
# session never silently depends on the server being up.
#
# ECO_STATUS_SERVER is a *shell* environment variable, read once here at
# import time - it has to be set in the environment the eco session is
# started from (before `eco-dev`/`eco` runs), not from inside an already
# running IPython session, where setting it does nothing:
#   ECO_STATUS_SERVER=http://saresb-vcons-03:8092 scripts/eco-dev -s bernina
# is used as the server URL instead of the default below.
#
# Whether the server is used at all is NOT decided here any more (2026-12-03):
# it is daq.config.use_running_status_server, a setting shared by every
# session (see DAQ_SETTINGS in eco/acquisition/daq_client.py). So "" / "off" /
# "none" / "false" / "0" in ECO_STATUS_SERVER no longer switch the server off;
# the Daq prints a warning when they contradict the shared setting, and the
# default URL is passed on instead.
#
# The default below is the *personal-checkout* status server used to develop
# and test this feature (see eco/status_server/DESIGN.md) - it is not yet a
# server started from the shared gac-bernina checkout, so treat it as a dev
# deployment: fine to rely on day to day, but not yet an officially operated
# service, and it can be restarted/moved without the same notice a
# production one would get.
_ECO_STATUS_SERVER_DEFAULT = "http://saresb-cons-04:8091"
_status_server = os.environ.get("ECO_STATUS_SERVER", _ECO_STATUS_SERVER_DEFAULT)
if _status_server.strip().lower() in ("", "off", "none", "false", "0"):
    _status_server = None
# The "daq: taking run status from status server ..." message itself is
# printed by Daq.__init__ (eco/acquisition/daq_client.py), not here - this
# module runs at namespace-build time regardless of Daq's lazy=True below, so
# printing here would announce the status server on every session (e.g. one
# that only ever opens camera widgets and never touches bernina.daq) instead
# of only when Daq is actually instantiated.

# Namespace-level handle for the same server: bernina.status_server.status()/
# .gui()/.restart()/.reinit(), plus the recording settings (mode, throttle
# interval, max element size, ...) as real, inspectable AdjustableMemory
# children - see eco.status_server.namespace_component's module docstring.
# Always built, even if this session is not itself using the server for
# status (_status_server is None, e.g. ECO_STATUS_SERVER=off) - the server
# keeps running regardless of any one session's ECO_STATUS_SERVER choice,
# and staying able to look at it/restart it is useful either way. Points at
# _status_server (the same env var Daq above reads) when that names an
# actual URL - e.g. ECO_STATUS_SERVER=http://saresb-vcons-03:8092 to inspect
# a test server instead of production - and falls back to the production
# default only when ECO_STATUS_SERVER is unset/off, so "off" (meaning "don't
# use one for status") doesn't also mean "point this object at nothing".
namespace.append_obj(
    "StatusServer",
    _status_server or _ECO_STATUS_SERVER_DEFAULT,
    module_name="eco.status_server.namespace_component",
    lazy=True,
    name="status_server",
)

namespace.append_obj(
    "Daq",
    instrument="bernina",
    status_server=_status_server or _ECO_STATUS_SERVER_DEFAULT,
    # every switch of the Daq (status server use, scan monitoring, speaking
    # the run number, sounds, ...) is kept here and shared by all sessions;
    # shown and changed as daq.config (see DAQ_SETTINGS in daq_client.py)
    settings_file="/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/daq_config.json",
    pgroup=NamespaceComponent(namespace, "config_bernina.pgroup"),
    channels_JF=NamespaceComponent(namespace, "channels_JF"),
    channels_BS=NamespaceComponent(namespace, "channels_BS"),
    channels_BSCAM=NamespaceComponent(namespace, "channels_BSCAM"),
    channels_CA=NamespaceComponent(namespace, "channels_CA"),
    config_JFs=NamespaceComponent(namespace, "config_JFs"),
    # pulse_id_adj="SLAAR21-LTIM01-EVR0:RX-PULSEID",
    pulse_id_adj="SARES20-CVME-01-EVR0:RX-PULSEID",
    event_master=NamespaceComponent(namespace, "event_master"),
    detectors_event_code=50,
    rate_multiplicator="auto",
    # The namespace-wide recording (start_scan_monitoring/end_scan_monitoring
    # -> aux/namespace_monitor.ixp.h5) is off for now. It attaches a CA
    # monitor to every monitorable channel for the length of the scan
    # (~10 400 channels, 3.7 s to attach, ~100 k updates in 15 s measured
    # here) and then has the status server encode thousands of escape
    # datasets, and that cost is not currently worth carrying on every run.
    # status.json and aliases.json are unaffected - those are snapshots, not
    # a recording, and still happen.
    #
    # This value only seeds the shared settings file the first time; after
    # that daq.config.scan_monitoring decides for every session (and
    # ECO_SCAN_MONITORING only warns). To record again:
    # daq.config.scan_monitoring.mv(True).
    scan_monitoring=False,
    name="daq",
    namespace=namespace,
    checker=NamespaceComponent(namespace, "checker"),
    run_table=NamespaceComponent(namespace, "run_table"),
    pulse_picker=NamespaceComponent(namespace, "xp"),
    elog=NamespaceComponent(namespace, "elog"),
    module_name="eco.acquisition.daq_client",
    lazy=True,
)


namespace.append_obj(
    "Scans",
    default_counters=[NamespaceComponent(namespace,"daq")],
    callbacks_start_scan=[],
    callbacks_end_step=[],
    callbacks_end_scan=[],
    # elog=elog,
    name="scans",
    module_name="eco.acquisition.scan",
    lazy=True,
)

# namespace.append_obj(
#     "Scans",
#     # data_base_dir="scan_data",
#     # scan_info_dir=f"/sf/bernina/data/{config_bernina.pgroup()}/res/scan_info",
#     default_counters=[],
#     callbacks_start_scan=[],
#     callbacks_end_step=[],
#     callbacks_end_scan=[],
#     name="scans_test",
#     module_name="eco.acquisition.scan",
#     lazy=True,
# )
