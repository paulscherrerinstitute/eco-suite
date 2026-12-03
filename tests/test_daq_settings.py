"""daq.config: the Daq's switches as adjustables in a settings file shared by
every session (DAQ_SETTINGS in eco.acquisition.daq_client), the old
attribute names reading and writing it, environment variables losing with a
warning, and the read-only children shown by `daq`."""

import json

import pytest

from eco.acquisition import daq_client
from eco.acquisition.daq_client import DAQ_SETTINGS, Daq

DEAD = "http://127.0.0.1:9"  # nothing listens: network reads fail at once


def make(path=None, **kwargs):
    kwargs.setdefault("broker_address", DEAD)
    kwargs.setdefault("broker_address_aux", DEAD)
    return Daq(name="daq", settings_file=path, **kwargs)


@pytest.fixture(autouse=True)
def no_env(monkeypatch):
    for var in ("ECO_SCAN_MONITORING", "ECO_STATUS_SERVER_WRITE_MODE", "ECO_STATUS_SERVER"):
        monkeypatch.delenv(var, raising=False)


def stored(path):
    return json.loads(path.read_text())["value"]


def test_constructor_values_seed_a_new_file(tmp_path):
    f = tmp_path / "daq_config.json"
    daq = make(f, scan_monitoring=False, speak_run_number=True)
    assert set(stored(f)) == set(DAQ_SETTINGS)
    assert stored(f)["scan_monitoring"] is False
    assert stored(f)["speak_run_number"] is True
    assert daq.scan_monitoring is False
    assert daq.config.scan_monitoring.get_current_value() is False


def test_the_file_decides_not_the_constructor(tmp_path):
    f = tmp_path / "daq_config.json"
    make(f, scan_monitoring=False)
    daq = make(f, scan_monitoring=True)  # a second session, other seed
    assert daq.scan_monitoring is False


def test_sessions_share_a_change(tmp_path):
    f = tmp_path / "daq_config.json"
    a, b = make(f), make(f)
    a.sound_alerts = True                       # the old attribute name
    assert stored(f)["sound_alerts"] is True
    assert b.config.sound_alerts.get_current_value() is True
    b.config.speak_run_number.set_target_value(True).wait()   # the adjustable
    assert a.speak_run_number is True


def test_missing_keys_are_added_to_an_existing_file(tmp_path):
    f = tmp_path / "daq_config.json"
    f.write_text(json.dumps({"value": {"sound_alerts": True}}))
    daq = make(f)
    assert daq.sound_alerts is True             # kept
    assert set(stored(f)) == set(DAQ_SETTINGS)  # the rest added
    assert stored(f)["sound_alerts"] is True


def test_without_a_file_settings_stay_in_the_object():
    a, b = make(), make()
    a.speak_run_number = True
    assert a.speak_run_number is True
    assert b.speak_run_number is False


def test_bare_instance_keeps_working():
    daq = Daq.__new__(Daq)  # how the other daq tests build one
    assert daq.status_server_write_mode == "server"
    daq.scan_monitoring = False
    assert daq.scan_monitoring is False


def test_write_mode_is_checked(tmp_path):
    daq = make(tmp_path / "c.json")
    with pytest.raises(ValueError):
        daq.status_server_write_mode = "bogus"
    daq.status_server_write_mode = "Client"
    assert daq.status_server_write_mode == "client"


@pytest.mark.parametrize("var, raw, key, seed", [
    ("ECO_SCAN_MONITORING", "1", "scan_monitoring", {"scan_monitoring": False}),
    ("ECO_STATUS_SERVER_WRITE_MODE", "client", "status_server_write_mode", {}),
    ("ECO_STATUS_SERVER", "off", "use_running_status_server", {}),
])
def test_a_contradicting_env_var_loses_with_a_warning(tmp_path, monkeypatch, capsys, var, raw, key, seed):
    f = tmp_path / "c.json"
    make(f, **seed)
    before = stored(f)[key]
    monkeypatch.setenv(var, raw)
    daq = make(f)
    out = capsys.readouterr().out
    assert f"{var}={raw} is ignored" in out and f"daq.config.{key}" in out
    assert getattr(daq, key) == before


def test_an_agreeing_env_var_is_quiet(tmp_path, monkeypatch, capsys):
    f = tmp_path / "c.json"
    make(f, scan_monitoring=False)
    monkeypatch.setenv("ECO_SCAN_MONITORING", "0")
    capsys.readouterr()
    make(f)
    assert "is ignored" not in capsys.readouterr().out


def test_unreadable_file_falls_back_to_the_last_value(tmp_path):
    f = tmp_path / "c.json"
    daq = make(f, speak_run_number=True)
    assert daq.speak_run_number is True
    f.write_text("not json")
    daq_client_store = daq._settings_store
    assert daq_client_store is not None
    import time

    time.sleep(0.3)  # past AdjustableFS's read cache
    assert daq.speak_run_number is True


def test_readouts_and_display(tmp_path):
    daq = make(tmp_path / "c.json", pgroup="p12345", status_server=None)
    assert daq.pgroup == "p12345"                       # still the value
    assert daq.__dict__["pgroup"].get_current_value() == "p12345"
    assert daq.status_server_url.get_current_value() is None
    assert daq.status_server_health.get_current_value() == "not used"
    assert daq.last_run_number.get_current_value() is None   # no broker here
    assert daq.detector_rate.get_current_value() is None     # no event master
    text = repr(daq)                                    # must not raise
    for name in ("speak_run_number", "scan_monitoring", "pgroup", "status_server_health"):
        assert name in text


def test_status_server_health_texts(tmp_path, monkeypatch):
    daq = make(tmp_path / "c.json", status_server="http://example:1")

    class Fake:
        def __init__(self, url, timeout=None):
            pass

        def health(self):
            return {"ready": True, "last_init_finished": __import__("time").time() - 7200}

    import eco.status_server.client as client

    monkeypatch.setattr(client, "StatusServerClient", Fake)
    assert daq.status_server_health.get_current_value().startswith("ready, namespace 2.0 h old")
    daq.use_running_status_server = False
    daq.status_server_health._get_cache = (0, None)  # past the 5 s cache
    assert daq._status_server_health() == "not used"
