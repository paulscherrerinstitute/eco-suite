"""File logs for long-running services (eco.utilities.logs).

The point of these is that the status server can be diagnosed from a
workstation rather than an ssh session on the console. The one property
that matters more than the logging itself: the default root is on
Kerberized NFS, so a service whose ticket has expired cannot write there -
and that is precisely when a log is wanted. Failing to open it must never
take the service down.
"""

import logging

import pytest

from eco.utilities import logs


@pytest.fixture(autouse=True)
def _fresh_module_state():
    """The module remembers what it installed and warned about, so tests
    would otherwise see each other's state."""
    logs._installed.clear()
    logs._warned.clear()
    root = logging.getLogger()
    before = list(root.handlers)
    yield
    for h in list(root.handlers):
        if h not in before:
            root.removeHandler(h)
            h.close()


def test_logs_land_under_a_per_host_directory(tmp_path):
    """Several consoles write into one shared root, so the host has to be in
    the path or they overwrite each other's files."""
    import socket

    path = logs.install_file_logging("svc", root=tmp_path)
    assert path is not None
    host = socket.gethostname().split(".")[0]
    assert path.parent.name == host
    assert path.name == "svc.log"


def test_the_general_log_receives_records(tmp_path):
    path = logs.install_file_logging("svc", root=tmp_path)
    logging.getLogger("eco.somewhere").warning("hello from a component")
    for h in logging.getLogger().handlers:
        h.flush()
    assert "hello from a component" in path.read_text()


def test_a_component_log_is_a_second_copy_not_a_move(tmp_path):
    """A sub-log is a view, not a redirect: the general log has to stay a
    complete record or it is no longer the thing you open first."""
    general = logs.install_file_logging(
        "svc", root=tmp_path, components={"werkzeug": "requests"}
    )
    logging.getLogger("werkzeug").warning("GET /health")
    for h in logging.getLogger().handlers + logging.getLogger("werkzeug").handlers:
        h.flush()

    sub = general.parent / "svc.requests.log"
    assert sub.exists()
    assert "GET /health" in sub.read_text()
    assert "GET /health" in general.read_text()


def test_installing_twice_does_not_double_every_record(tmp_path):
    """POST /admin/restart re-execs the process; an entry point that ran
    twice in one interpreter must not end up writing everything twice."""
    first = logs.install_file_logging("svc", root=tmp_path)
    second = logs.install_file_logging("svc", root=tmp_path)
    assert first == second

    logging.getLogger("eco.x").warning("once")
    for h in logging.getLogger().handlers:
        h.flush()
    assert first.read_text().count("once") == 1


def test_an_unwritable_root_falls_back_instead_of_raising(tmp_path, monkeypatch, capsys):
    """The failure this is built around: no Kerberos ticket for /sf. The
    service must keep running, and must say where the log actually went."""
    unwritable = tmp_path / "shared"
    unwritable.mkdir()
    unwritable.chmod(0o500)
    home = tmp_path / "home"
    monkeypatch.setattr(logs, "FALLBACK_ROOT", str(home))
    try:
        path = logs.install_file_logging("svc", root=unwritable)
    finally:
        unwritable.chmod(0o700)

    assert path is not None
    assert home in path.parents
    out = capsys.readouterr().out
    assert str(unwritable) in out and str(home) in out


def test_the_fallback_is_announced_once_only(tmp_path, monkeypatch, capsys):
    unwritable = tmp_path / "shared"
    unwritable.mkdir()
    unwritable.chmod(0o500)
    monkeypatch.setattr(logs, "FALLBACK_ROOT", str(tmp_path / "home"))
    try:
        logs.log_dir(root=unwritable)
        capsys.readouterr()
        logs.log_dir(root=unwritable)
        assert capsys.readouterr().out == ""
    finally:
        unwritable.chmod(0o700)


def test_the_root_is_configurable_by_environment(tmp_path, monkeypatch):
    monkeypatch.setenv(logs.ENV_ROOT, str(tmp_path / "elsewhere"))
    assert logs.log_root() == tmp_path / "elsewhere"
    monkeypatch.delenv(logs.ENV_ROOT)
    assert logs.log_root() == __import__("pathlib").Path(logs.DEFAULT_ROOT)


def test_the_default_root_is_the_shared_tree():
    """Named explicitly: changing it moves where every service writes."""
    assert logs.DEFAULT_ROOT == "/sf/bernina/config/eco-logs"
