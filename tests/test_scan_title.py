"""One-line scan titles (eco.acquisition.scan_title): the generic dict form,
and eco scans -- StepScans, scan_info dicts and scan_info files."""

import json

import matplotlib

matplotlib.use("Agg")

import pytest

from eco.acquisition.scan_title import eco_scan_title, main, scan_title


def test_generic_1d():
    s = {"variable": "Temperature", "start": 10, "stop": 300, "points": 50, "unit": "K"}
    assert scan_title(s) == "1D scan: Temperature 10→300 K (50 pts)"


def test_generic_2d_with_step():
    s = {
        "axes": [
            {"variable": "Voltage", "start": -1, "stop": 1, "points": 21, "unit": "V"},
            {"variable": "Field", "start": 0, "stop": 5, "step": 0.5, "unit": "T"},
        ],
        "type": "2D",
    }
    assert scan_title(s) == "2D scan: Voltage -1→1 V (21 pts) × Field 0→5 T (11 pts)"


def test_generic_non_numeric_values():
    s = {"variable": "filter", "values": ["out", "Al50", "Al100"]}
    assert scan_title(s) == "1D scan: filter out→Al100 (3 pts)"


def _info(params, values):
    return {"scan_parameters": params, "scan_values_all": values}


def test_eco_line_info():
    info = _info(
        {
            "name": ["mono.energy"],
            "grid_specs": None,
            "mesh_specs": {"dimension_names": ["mono.energy"], "units": ["eV"], "kind": "line"},
        },
        [[7100.0], [7105.0], [7110.0]],
    )
    assert eco_scan_title(info) == "1D scan: mono.energy 7100→7110 eV (3 pts)"


def test_eco_path_info_comoving():
    info = _info(
        {
            "name": ["x", "y"],
            "mesh_specs": {"dimension_names": ["x", "y"], "units": ["mm", ""], "kind": "path"},
        },
        [[0, 10], [1, 20], [2, 30]],
    )
    assert eco_scan_title(info) == "1D scan: x 0→2 mm, y 10→30 (3 pts)"


def test_eco_grid_info_with_comoving_dimension(tmp_path):
    info = _info(
        {
            "name": ["a", "b", "c"],
            "grid_specs": {
                "shape": [2, 3],
                "positions": [[[0, 5], [1, 6]], [0.1, 0.2, 0.3]],
                "grid_dimension_names": [["a", "b"], "c"],
            },
            "mesh_specs": {"dimension_names": ["dim_0", "c"], "units": ["", "deg"], "kind": "grid"},
        },
        [[0, 5, 0.1]] * 6,
    )
    title = "2D grid scan: a 0→1, b 5→6 (2 pts) × c 0.1→0.3 deg (3 pts), 6 steps"
    assert eco_scan_title(info) == title
    path = tmp_path / "scan_info.json"
    path.write_text(json.dumps(info))
    assert eco_scan_title(path) == title


def test_cli(tmp_path, capsys):
    path = tmp_path / "scans.json"
    path.write_text(json.dumps([{"variable": "T", "start": 1, "stop": 2, "points": 2}]))
    assert main([str(path)]) == 0
    assert capsys.readouterr().out == "1D scan: T 1→2 (2 pts)\n"


# real scans against the simulated signals


@pytest.fixture
def sim(tmp_path, monkeypatch):
    from eco.devices_general.simulated_signals import SimulatedSignals

    monkeypatch.chdir(tmp_path)
    return SimulatedSignals(axis="ideal")


def test_real_ascan(sim):
    from eco.acquisition.scan import Scans

    s = Scans().ascan(sim.peak.x, 0, 1, 2, 0.02, counters=[sim.peak.signal], return_at_end=False)
    assert eco_scan_title(s.scan_info) == "1D scan: sim.peak.x 0→1 mm (3 pts)"
    assert eco_scan_title(s).endswith(": sim.peak.x 0→1 mm (3 pts)")


def test_real_meshscan(sim):
    from eco.acquisition.scan import Scans

    s = Scans().meshscan(
        (sim.peak2d.x, 0, 1, 1), (sim.peak2d.y, 0, 1, 1), exposure_def=0.02,
        counters=[sim.peak2d.signal], return_at_end=False,
    )
    title = eco_scan_title(s.scan_info)
    assert title == "2D grid scan: sim.peak2d.x 0→1 mm (2 pts) × sim.peak2d.y 0→1 mm (2 pts), 4 steps"


def test_real_acquire(sim):
    from eco.acquisition.scan import Scans

    s = Scans().acquire(0.02, counters=[sim.peak.signal])
    assert eco_scan_title(s.scan_info) == "acquisition"


# the DAQ client's run post: heading in the message, table attached


def test_run_elog_heading():
    from eco.acquisition.daq_client import run_elog_heading

    t = "1D scan: x 0→1 mm (3 pts)"
    assert run_elog_heading(7, "sample A", t) == "Run 7: sample A — 1D scan: x 0→1 mm (3 pts)"
    assert run_elog_heading(7, "", t) == "Run 7: 1D scan: x 0→1 mm (3 pts)"
    assert run_elog_heading(7, "  sample A ", None) == "Run 7: sample A"
    assert run_elog_heading(7) == "Run 7"


class _FakeElog:
    def post(self, *args, text_encoding="markdown", pgroup=None):
        from pathlib import Path

        self.text_encoding, self.pgroup = text_encoding, pgroup
        self.message = args[0]
        self.files = {a.name: a.read_text() for a in args[1:] if isinstance(a, Path)}
        self.paths = [a for a in args[1:] if isinstance(a, Path)]
        return [None, "message-id"]


def test_daq_scan_message_to_elog(sim):
    import types

    from eco.acquisition.daq_client import Daq
    from eco.acquisition.scan import Scans

    s = Scans().ascan(
        sim.peak.x, 0, 1, 2, 0.02, counters=[sim.peak.signal],
        return_at_end=False, description="sample <A>",
    )
    elog = s._elog = _FakeElog()
    s.daq_run_number = types.SimpleNamespace(get_current_value=lambda: 12)
    Daq.scan_message_to_elog(types.SimpleNamespace(pgroup="p12345", name="daq"), scan=s)

    assert elog.text_encoding == "html"
    assert elog.message.startswith("<h4>Run 12: sample &lt;A&gt; — ")
    assert elog.message.endswith("sim.peak.x 0→1 mm (3 pts)</h4>")
    assert "<table" not in elog.message  # the table is attached, not inline
    page = elog.files["run0012_status.html"]
    assert page.startswith("<!doctype html>") and "<table" in page
    assert any(name.endswith(".json") for name in elog.files)
    assert not elog.paths[0].exists()  # the temporary page is gone after posting
    assert s.counter_scratch("daq")["elog_id"] == "message-id"


def test_status_to_elog_inline_table_unchanged(sim):
    from eco.acquisition.scan import Scans

    s = Scans().ascan(sim.peak.x, 0, 1, 2, 0.02, counters=[sim.peak.signal], return_at_end=False)
    elog = _FakeElog()
    s.status_to_elog(text="hello", elog=elog, attach_status_file=False)
    assert "<table" in elog.message and elog.files == {}
