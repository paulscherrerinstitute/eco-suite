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


# --------------------------------------------------------------------------
# the stdout sink
#
# What this guards is a real 16 GB file: a service's raw stdout written with
# `nohup ... >> file` and nothing to bound it. The sink's two promises are
# that the total stays bounded and that it never takes the service with it.


import io
import subprocess
import sys
from pathlib import Path

from eco.utilities import logs


class _Pipe:
    """stdin-like: readline() returns b"" at the end, as a real pipe does."""

    def __init__(self, lines):
        self._stream = io.BytesIO(b"".join(lines))

    def readline(self):
        return self._stream.readline()


def test_the_total_on_disk_is_bounded(tmp_path):
    target = tmp_path / "out.log"
    lines = [b"x" * 99 + b"\n" for _ in range(500)]  # 50 kB of input
    logs.rotating_sink(target, max_bytes=1000, backups=2, stream=_Pipe(lines))

    files = sorted(tmp_path.glob("out.log*"))
    total = sum(f.stat().st_size for f in files)
    assert total <= 3 * 1000, f"{total} bytes in {[f.name for f in files]}"
    assert len(files) == 3, "oldest rotations must be deleted, not kept"


def test_the_newest_output_is_the_one_kept(tmp_path):
    """Rotating the wrong way round would keep the useless half."""
    target = tmp_path / "out.log"
    lines = [f"line {i}\n".encode() for i in range(500)]
    logs.rotating_sink(target, max_bytes=500, backups=2, stream=_Pipe(lines))
    assert target.read_text().strip().endswith("line 499")


def test_an_unwritable_target_drains_instead_of_dying(tmp_path):
    """A sink that exits closes the pipe, and the next print in the service
    raises BrokenPipeError somewhere that is not expecting one. Dropping the
    output is the acceptable failure; taking the server down is not."""
    target = tmp_path / "nope" / "deeper"   # a directory, not a file
    target.mkdir(parents=True)
    logs.rotating_sink(target, max_bytes=100, backups=1,
                       stream=_Pipe([b"a\n"] * 100))
    # got here without raising, and consumed the whole stream


def test_it_recovers_when_the_target_becomes_writable(tmp_path):
    """The disk filling up is temporary; the sink must not be."""
    target = tmp_path / "gone" / "out.log"

    class _MakesDirHalfway:
        def __init__(self):
            self.n = 0

        def readline(self):
            self.n += 1
            if self.n == 3:
                target.parent.mkdir(parents=True, exist_ok=True)
            return b"line\n" if self.n <= 5 else b""

    logs.rotating_sink(target, stream=_MakesDirHalfway())
    assert target.exists() and target.read_bytes().count(b"line") >= 2


def test_running_it_as_a_script_does_not_import_eco(tmp_path):
    """It is the right-hand side of a pipe and has to start at once; a cold
    `import eco` is ~50 s and pulls in EPICS and Qt to copy bytes."""
    target = tmp_path / "out.log"
    script = Path(logs.__file__)
    proc = subprocess.run(
        [sys.executable, "-X", "importtime", str(script), "sink", str(target)],
        input=b"hello\n", capture_output=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr.decode()[-2000:]
    assert target.read_bytes() == b"hello\n"
    imported = proc.stderr.decode()
    assert " eco" not in imported and "eco." not in imported, \
        "the sink must not import the eco package"
