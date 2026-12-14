"""eco.utilities.site_config -- values that belong to the beamline, not to the code.

eco's source is public. Addresses of controllers, host names of services,
names of accounts and secret-store entries are facts about one beamline, and
they are kept where the beamline keeps its configuration: the file behind
``config_bernina``,

    /sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/bernina_config.json

(``$ECO_SITE_CONFIG`` names another file, e.g. for a test). Code reads such a
value with ``site_config.get("robot_host")`` or, where it cannot go on without
it, ``site_config.require("robot_host", "the robot controller")``; the docs
say "set ``robot_host`` in the beamline configuration" and never the value.

This is not a place for secrets: the configuration tree is readable (and
writable) by the whole beamline group, on purpose. Passwords and tokens stay in
gopass or in files only their owner can read.

Reading never imports the Namespace and never raises for a missing or
unreadable file (``get`` returns the default; ``require`` says what to set and
where), so code that uses it works off-site -- on GitHub, the docs builder, a
laptop -- as long as it does not need the value.
"""

import json
import os
from pathlib import Path

#: the beamline's configuration file (config_bernina)
SITE_CONFIG = Path("/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/bernina_config.json")


def path():
    """The configuration file in use: $ECO_SITE_CONFIG, else SITE_CONFIG."""
    env = os.environ.get("ECO_SITE_CONFIG")
    return Path(env).expanduser() if env else SITE_CONFIG


def load():
    """The whole configuration as a dict ({} if the file is missing or unreadable)."""
    try:
        data = json.loads(path().read_text())
    except (OSError, ValueError):
        return {}
    if isinstance(data, dict) and set(data) == {"value"} and isinstance(data["value"], dict):
        data = data["value"]  # as config_bernina (an AdjustableObject) stores it
    return data if isinstance(data, dict) else {}


def get(key, default=None):
    """The value of `key` ("robot_host", or dotted: "status_server.url"), else `default`."""
    value = load()
    for part in key.split("."):
        if not isinstance(value, dict) or part not in value:
            return default
        value = value[part]
    return value


def require(key, what):
    """The value of `key`; a LookupError naming the key and the file when it is not set."""
    value = get(key)
    if value in (None, ""):
        raise LookupError(
            f"{what} is not configured: set \"{key}\" in the beamline configuration {path()} "
            f"(config_bernina.{key} in a session), or pass it explicitly"
        )
    return value
