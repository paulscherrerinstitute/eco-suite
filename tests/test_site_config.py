"""eco.utilities.site_config: beamline-specific values come from the beamline
configuration, not from eco's (public) source -- and code that needs one says
where to set it instead of failing obscurely."""
import json

import pytest

from eco.bernina_robot_server.config import RobotServerConfig
from eco.utilities import site_config


@pytest.fixture
def site(tmp_path, monkeypatch):
    path = tmp_path / "bernina_config.json"
    monkeypatch.setenv("ECO_SITE_CONFIG", str(path))
    monkeypatch.delenv("ECO_ROBOT_HOST", raising=False)
    return path


def test_values_and_defaults(site):
    assert site_config.load() == {} and site_config.get("robot_host", "x") == "x"  # no file: defaults
    site.write_text(json.dumps({"robot_host": "ctrl", "status_server": {"url": "http://srv:1"}}))
    assert site_config.get("robot_host") == "ctrl"
    assert site_config.get("status_server.url") == "http://srv:1"
    assert site_config.get("status_server.port") is None
    site.write_text("not json")
    assert site_config.load() == {}


def test_require_says_what_to_set_and_where(site):
    with pytest.raises(LookupError, match=r'set "robot_host" in the beamline configuration .*bernina_config.json'):
        site_config.require("robot_host", "the robot controller")


def test_robot_server_takes_the_host_from_the_site(site, monkeypatch):
    assert RobotServerConfig().robot_host is None  # no address in the code
    with pytest.raises(LookupError, match="robot_host"):
        RobotServerConfig().controller_host()
    site.write_text(json.dumps({"robot_host": "from-site"}))
    assert RobotServerConfig().controller_host() == "from-site"
    monkeypatch.setenv("ECO_ROBOT_HOST", "from-env")
    assert RobotServerConfig().controller_host() == "from-env"
    assert RobotServerConfig(robot_host="explicit").controller_host() == "explicit"


def test_the_file_as_config_bernina_stores_it(site):
    # an AdjustableObject keeps its dict under "value"
    site.write_text(json.dumps({"value": {"pgroup": "p1", "ei_shared_dir": "/shared"}}))
    assert site_config.get("pgroup") == "p1" and site_config.get("ei_shared_dir") == "/shared"
