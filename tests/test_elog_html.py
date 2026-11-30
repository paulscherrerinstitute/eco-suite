"""Logbook attachment pages (eco.utilities.elog_html): the interactive plot
from a matplotlib figure, the status tree, and their use in status_to_elog
and in a counter's end-of-scan post. The plot's script is checked in a
browser by hand (see docs/elog_run_posts.md)."""

import json
import re

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import numpy as np
import pytest

from eco.utilities import elog_html


def _data_of(page):
    m = re.search(r"<script type='application/json' id='plot-data'>(.*?)</script>", page, re.S)
    return json.loads(m.group(1))


def test_page_forbids_network():
    page = elog_html.html_page("<p>x</p>", title="t")
    assert "Content-Security-Policy" in page and "default-src 'none'" in page
    assert "http://" not in page and "https://" not in page


def test_plot_from_errorbar_figure():
    fig, ax = plt.subplots()
    x = np.array([0.0, 1.0, 2.0])
    ax.errorbar(x, [1.0, np.nan, 3.0], yerr=[0.1, 0.2, 0.3], fmt="o-", label="diode")
    ax.plot(x, [3, 2, 1], "--", label="_hidden")
    ax.set_xlabel("x (mm)")
    ax.set_yscale("log")
    d = elog_html.plot_data_from_figure(fig)
    (panel,) = d["panels"]
    assert panel["xlabel"] == "x (mm)" and panel["ylog"] and not panel["xlog"]
    eb, line = panel["traces"]
    assert eb["name"] == "diode" and eb["y"] == [1.0, None, 3.0]
    assert eb["yerr"][0] == pytest.approx(0.1) and eb["yerr"][2] == pytest.approx(0.3)
    assert line["name"] == "" and line["markers"] is False and line["lines"] is True
    plt.close(fig)


def test_plot_page_data_cannot_close_the_script():
    data = {"title": "</script><script>alert(1)</script>", "panels": [
        {"xlabel": "a&b", "ylabel": "", "traces": [elog_html.trace([0, 1], [1, float("inf")])]}]}
    page = elog_html.interactive_plot_html(data)
    assert "</script><script>alert" not in page
    back = _data_of(page)
    assert back["title"] == data["title"] and back["panels"][0]["traces"][0]["y"] == [1.0, None]


def test_shared_x_panels():
    fig, axs = plt.subplots(2, 1, sharex=True)
    axs[0].plot([0, 1], [0, 1])
    axs[1].plot([0, 1], [1, 0])
    d = _data_of(elog_html.interactive_plot_html(fig, title="two"))
    assert d["sharex"] and len(d["panels"]) == 2 and d["title"] == "two"
    plt.close(fig)


def test_dict_tree_opens_only_the_top():
    tree = elog_html.dict_tree_html({"a": {"b": {"c": 1}}, "l": [1, 2]}, key="s", open_levels=1)
    assert tree.startswith("<details open><summary>s</summary>")
    assert "<details><summary>a</summary>" in tree and "<details><summary>l [2]</summary>" in tree


# in eco: status_to_elog and the counter's post


class _FakeElog:
    def post(self, *args, text_encoding="markdown", pgroup=None):
        from pathlib import Path

        self.message = args[0]
        self.files = {a.name: a.read_text(errors="replace") for a in args[1:] if isinstance(a, Path)}
        self.paths = [a for a in args[1:] if isinstance(a, Path)]
        return [None, "id"]


@pytest.fixture
def sim(tmp_path, monkeypatch):
    from eco.devices_general.simulated_signals import SimulatedSignals

    monkeypatch.chdir(tmp_path)
    return SimulatedSignals(axis="ideal")


def test_status_to_elog_figures_and_status_page(sim):
    from eco.acquisition.scan import Scans

    s = Scans().ascan(sim.peak.x, 0, 1, 2, 0.02, counters=[sim.peak.signal], return_at_end=False)
    fig, ax = plt.subplots()
    ax.plot([0, 1], [1, 2])
    elog = _FakeElog()
    s.status_to_elog(
        text="t", elog=elog, attach_display="file", display_filename="run0001_status.html",
        figures=[fig], figure_stem="run0001_plot",
    )
    assert list(elog.files)[:3] == ["run0001_plot.png", "run0001_plot.html", "run0001_status.html"]
    status = elog.files["run0001_status.html"]
    assert "<table" in status and "Full status" in status and "<details open>" in status
    assert "<table" not in elog.message
    assert not any(p.exists() for p in elog.paths[:3])  # temporary files removed
    plt.close(fig)


def test_counter_quick_scan_post_has_interactive_plot(sim, tmp_path):
    from eco.acquisition.scan import Scans

    s = Scans().ascan(sim.peak.x, 0, 1, 4, 0.02, counters=[sim.peak.signal], return_at_end=False)
    elog = _FakeElog()
    s.counters[0].store_arrays(s, filename="quick.esc.h5", directory=tmp_path, elog=elog)
    assert {"quick.png", "quick.html"} <= set(elog.files)
    d = _data_of(elog.files["quick.html"])
    assert d["panels"] and d["panels"][0]["xlabel"]
    assert (tmp_path / "quick.html").exists()  # kept next to the data and the PNG
