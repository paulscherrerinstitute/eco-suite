"""eco.ei (%ei): API key lookup, namespace context without initialising
anything, retrieval and prompt, follow-ups, the streamed answer from an
OpenAI-style server (a local fake), and the magic's options."""
import io
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from _light_eco import ensure_eco_importable

ensure_eco_importable()

import eco.ei as ei
import eco.logs_ask as la


# -- fixtures ---------------------------------------------------------------------


def _index(tmp_path):
    # the package directory's name is the module prefix: "eco.attenuator"
    logs, docs, src = tmp_path / "logs", tmp_path / "docs", tmp_path / "eco"
    for d in (logs, docs, src):
        d.mkdir()
    records = [
        {"t": 1.0, "event": "session_start", "kind": "console", "label": "bernina"},
        {"t": 2.0, "event": "input", "code": "att.set_transmission(0.1)"},
        {"t": 2.1, "event": "result", "text": "done"},
        {"t": 3.0, "event": "input", "code": "%ei how do I set the transmission?"},
        {"t": 3.1, "event": "stream", "text": "use att.set_transmission -- an answer, not history"},
    ]
    (logs / "20261020_090000_console_aaaa.jsonl").write_text("\n".join(json.dumps(r) for r in records) + "\n")
    (docs / "scanning.md").write_text("# Scanning\n\n## Mesh\n\nscans.scan((mot1, 0, 1, 10), (mot2, 0, 1, 5)) is a mesh scan.\n")
    (src / "attenuator.py").write_text(
        '"""module"""\n'
        "class AttenuatorAramis(Assembly):\n"
        '    """Solid attenuator of Aramis."""\n'
        "    def __init__(self, Id, name=None):\n        pass\n"
        "    def set_transmission(self, value, wait=True):\n"
        '        """Set the transmission (0..1)."""\n'
        "    def _private(self):\n        pass\n"
        "    def undocumented(self):\n        pass\n"
        "def _hidden():\n    pass\n"
        r'X = "\d"  # an invalid escape: no SyntaxWarning may leak' "\n"
    )
    (src / "swissfel.py").write_text(
        "class SwissFel(Assembly):\n"
        "    def __init__(self, name=None):\n"
        '        self._append(DetectorPvData, "SARFE10:INTENSITY", name="aramis_pulse_energy")\n'
        '        self._append(UndulatorK, name="aramis_photon_energy_undulators", is_display=True)\n'
        '        self._append(DetectorPvData, "X", name="aramis_pulse_energy")\n'
        '        self._append(DetectorPvData, "Y", name=some_variable)\n'
    )
    # an analysis package with its docs and an example notebook
    esc, esc_docs, esc_examples = tmp_path / "escape", tmp_path / "escape-docs", tmp_path / "escape-examples"
    for d in (esc, esc_docs, esc_examples):
        d.mkdir()
    (esc / "array.py").write_text(
        "class Array:\n"
        '    """Event-indexed data."""\n'
        "    def digitize(self, bins):\n"
        '        """Categorize events into bins of this array."""\n'
    )
    (esc / "exafs.py").write_text(
        "def energy_to_k(energy, e0):\n"
        '    """Convert photon energy (eV) to wavenumber k."""\n'
        "def k_to_energy(k, e0):\n"
        '    """Convert wavenumber k back to photon energy (eV)."""\n'
    )
    (esc_docs / "array_operations.md").write_text("# Arrays\n\n## Binning\n\nUse `delay.digitize(bins).categorize(sig)` to bin events.\n")
    nb = {"cells": [
        {"cell_type": "markdown", "source": ["# Pump-probe\n", "\n", "## Step 1 - bin by delay\n"]},
        {"cell_type": "code", "source": ["binned = delay.digitize(bins)\n", "binned.categorize(sig)"]},
        {"cell_type": "code", "source": ["   "]},
    ]}
    (esc_examples / "pump_probe.ipynb").write_text(json.dumps(nb))
    (esc_examples / ".ipynb_checkpoints").mkdir()
    (esc_examples / ".ipynb_checkpoints" / "pump_probe-checkpoint.ipynb").write_text(json.dumps(nb))
    db = tmp_path / "idx.sqlite"
    la.build_index(
        db_path=db, log_dir=logs,
        doc_dirs=(docs, (esc_docs, "escape: ")),
        src_dirs=(src, esc),
        example_dirs=[(esc_examples, "escape: ")],
    )
    return db


def test_escape_sources_are_indexed_with_their_labels(tmp_path):
    db = _index(tmp_path)
    examples = la.search("digitize bins", k=10, db_path=db, kinds=("example",))
    assert [(h.context, h.text) for h in examples] == [
        ("escape: pump_probe.ipynb > Step 1 - bin by delay", "binned = delay.digitize(bins)\nbinned.categorize(sig)")
    ]  # the checkpoint copy and the blank cell are not indexed
    assert examples[0].cite() == "[example escape: pump_probe.ipynb > Step 1 - bin by delay]"
    api = la.search("digitize", k=10, db_path=db, kinds=("api",), context_prefix="escape.")
    assert {h.context for h in api} == {"escape.array.Array", "escape.array.Array.digitize"}
    assert not la.search("digitize", k=10, db_path=db, kinds=("api",), context_prefix="eco.")
    docs = la.search("binning", k=10, db_path=db, kinds=("doc",), exclude_prefix="escape: ")
    assert docs == []
    assert la.search("binning", k=10, db_path=db, kinds=("doc",))[0].context == "escape: array_operations.md > Binning"


def test_escape_questions_get_escape_context_and_the_primer(tmp_path, monkeypatch):
    backend = _FakeBackend()
    a = _assistant(tmp_path, backend)
    primer = tmp_path / "primer.md"
    primer.write_text("Arrays are indexed by pulse id.")
    a.config["topics"]["escape"]["primer"] = str(primer)
    # by a word of the topic, and by the matches (no topic word here)
    assert a.topic("escape: bin my data") == "escape"
    assert a.topic("how do I digitize by delay bins?") == "escape"
    assert a.topic("how do I set the attenuator transmission?") is None

    a.ask("how do I digitize by delay bins?", report=None)
    system, user = backend.calls[0][0]["content"], backend.calls[0][-1]["content"]
    assert "escape primer" in system and "indexed by pulse id" in system
    assert "[example escape: pump_probe.ipynb > Step 1 - bin by delay]\n```python\nbinned = delay.digitize(bins)" in user
    assert "[api escape.array.Array.digitize]" in user
    # a follow-up stays on the topic
    assert a.topic("and with 50 bins?") == "escape"

    a.ask("how do I set the attenuator transmission?", new=True, report=None)
    system, user = backend.calls[1][0]["content"], backend.calls[1][-1]["content"]
    assert "escape primer" not in system and "[api escape." not in user and "[api eco.attenuator" in user


def test_index_sources_find_packages_without_importing(tmp_path, monkeypatch):
    import importlib.util
    import sys
    import types

    pkg = tmp_path / "escape"
    repo = tmp_path / "escape-fel"
    for d in (pkg, repo / "docs", repo / "examples"):
        d.mkdir(parents=True)
    spec = types.SimpleNamespace(submodule_search_locations=[str(pkg)])
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: spec if name == "escape" else None)
    cfg = _config()
    cfg["sources"]["repos"]["escape: "] = [str(tmp_path / "missing"), str(repo)]
    cfg["sources"]["example_dirs"] = {"mine: ": [str(tmp_path / "nbs")]}
    from eco.ei_eco import EcoHost

    # eco's host alone: escape's own host (a checkout on PYTHONPATH) would add its directories
    src = ei.Assistant(None, config=cfg, db_path=tmp_path / "x.sqlite", host=EcoHost()).index_sources()
    assert src["src_dirs"] == [la.SRC_DIR, pkg]
    assert src["doc_dirs"] == [la.DOCS_DIR, (repo / "docs", "escape: ")]
    assert src["example_dirs"] == [(pkg, "escape: "), (repo / "examples", "escape: "), (tmp_path / "nbs", "mine: ")]
    assert "escape" not in sys.modules or not isinstance(sys.modules["escape"], types.SimpleNamespace)


class _LazyProxy:
    """Stands in for eco.utilities.config.Proxy: any attribute access is
    'initialisation' and fails the test."""

    def __getattr__(self, item):
        raise AssertionError(f"lazy component touched: .{item}")


class _Leaf:
    def get_current_value(self):
        return 1

    def set_target_value(self, v):
        pass


class _Device:
    def _append(self):
        pass


class AttenuatorAramis:  # a factory, as Namespace._factory_info stores it
    pass


class _FakeNamespace:
    def __init__(self):
        mono = _Device()
        mono.alias = object()
        energy = _Leaf()
        energy.__dict__["alias"] = object()
        mono.energy = energy
        mono.not_a_component = 3
        self.initialized_items = {"mono": mono}
        self.lazy_items = {"att": _LazyProxy()}
        self.failed_items = {"broken": None}
        self._factory_info = {
            "att": {"obj_factory": AttenuatorAramis, "module_name": "eco.xoptics.attenuator_aramis"},
            "mono": {"obj_factory": "DoubleCrystalMono", "module_name": "eco.xoptics.dcm_new"},
            "broken": {"obj_factory": "Thing", "module_name": None},
        }

    @property
    def lazy_names(self):
        return set(self.lazy_items)

    @property
    def failed_names(self):
        return set(self.failed_items)

    @property
    def all_names(self):
        return set(self.lazy_items) | set(self.failed_items) | set(self.initialized_items)


class _FakeBackend:
    def __init__(self, reply="Use `att`:\n\n```python\natt.set_transmission(0.1)\n```\n"):
        self.reply, self.calls = reply, []

    def chat(self, messages, on_delta=None, stop=None):
        self.calls.append(messages)
        if on_delta:
            for piece in (self.reply[:5], self.reply[5:]):
                on_delta(piece)
        return self.reply


@pytest.fixture(autouse=True)
def _no_background_refresh(monkeypatch):
    monkeypatch.setenv("ECO_EI_BACKGROUND", "0")  # register_magic must not start a thread in tests
    yield
    ei.stop_background_refresh()


def _config():
    cfg = json.loads(json.dumps(ei.DEFAULT_CONFIG))
    cfg["reindex_interval"] = 1e9  # the test index is built by hand
    cfg["scilog_default"] = None  # no network
    cfg["elog_logbooks"] = None
    cfg["check_code"] = False  # tests/test_ei_check.py
    cfg["storage"] = False  # no network: tests/test_ei_tools.py
    cfg["howtos"] = {"enabled": False, "indexes": []}  # not this machine's index: tests/test_ei_howtos.py
    cfg["shared_dir"] = "/nonexistent/ei-shared"
    cfg["origin"] = "none"  # not wherever this test runs: tests of origin set it  # never the beamline's shared folder: tests/test_ei_shared.py
    return cfg


def _assistant(tmp_path, backend=None, namespace=None):
    db = _index(tmp_path)
    a = ei.Assistant(namespace, config=_config(), backend=backend, db_path=db)
    a._indexed_at = 1e18
    return a


class _FelNamespace(_FakeNamespace):
    def __init__(self):
        super().__init__()
        self.lazy_items["fel"] = _LazyProxy()
        self._factory_info["fel"] = {"obj_factory": "SwissFel", "module_name": "eco.fel.swissfel"}


def test_a_device_question_stays_on_eco_and_gets_the_device_class(tmp_path):
    """'energy' matches more escape items than eco ones; naming `fel`
    decides it, and SwissFel's components tell which energy is which."""
    backend = _FakeBackend()
    q = "how to see the fel energy?"
    (tmp_path / "plain").mkdir()
    (tmp_path / "ns").mkdir()
    assert _assistant(tmp_path / "plain", backend).topic(q) == "escape"  # by the vote alone
    a = _assistant(tmp_path / "ns", backend, _FelNamespace())
    assert a.namespace.named(q) == [("fel", "SwissFel")]
    assert a.namespace.named("the attenuator") == []  # names, not words that match them
    assert a.topic(q) is None
    hits = a.retrieve(q, follow_up=False)
    assert hits[0].context == "eco.swissfel.SwissFel"
    a.ask(q, report=None)
    user = backend.calls[-1][-1]["content"]
    assert "components: aramis_pulse_energy (DetectorPvData), aramis_photon_energy_undulators (UndulatorK)" in user
    assert "fel: SwissFel [lazy]" in user and "[api escape." not in user


# -- index additions (logs_ask) ----------------------------------------------------


def test_api_chunks_and_skipped_ei_commands(tmp_path, recwarn):
    db = _index(tmp_path)
    assert not [w for w in recwarn if issubclass(w.category, SyntaxWarning)]
    api = {h.context: h.text for h in la.search("attenuator transmission", k=20, db_path=db, kinds=("api",))}
    cls = next(v for k, v in api.items() if k.endswith(".AttenuatorAramis"))
    assert "AttenuatorAramis(Id, name=None)" in cls and "Solid attenuator" in cls
    assert "set_transmission" in cls and "undocumented" in cls and "_private" not in cls
    assert any("set_transmission(value, wait=True): Set the transmission" in v for v in api.values())
    commands = [h.text for h in la.search("transmission", k=20, db_path=db, kinds=("command",))]
    assert commands == ["att.set_transmission(0.1)"]  # the %ei question is not history


def test_api_chunks_list_assembly_components():
    tree = la.ast.parse(
        "class A:\n"
        "    def __init__(self):\n"
        '        self._append(Motor, "PV", name="x")\n'
        '        self._append("Lazy", name="y")\n'
        '        self._append(Motor, "PV2", name="x")\n'
        "        self._append(Motor, name=computed)\n"
        "        other.append(Motor, name='z')\n"
    )
    assert la._appended_components(tree.body[0]) == ["x (Motor)", "y ('Lazy')"]


def test_an_older_api_extraction_is_redone_without_dropping_the_rest(tmp_path, monkeypatch):
    db = _index(tmp_path)
    con = la.sqlite3.connect(db)
    con.execute("INSERT INTO items VALUES ('a scilog post', 'p1', 'scilog', 'ok', '', 0, 'scilog', 'scilog:1')")
    con.execute("UPDATE meta SET value = '1' WHERE key = 'api_version'")
    con.commit()
    con.close()
    monkeypatch.setattr(la, "_appended_components", lambda node: ["marker_component (X)"])
    result = la.build_index(db_path=db, log_dir=tmp_path / "logs", doc_dirs=(), src_dirs=(tmp_path / "eco",))
    assert result["files_indexed"] == 2  # both source files read again, nothing else
    assert la.search("marker_component", k=5, db_path=db, kinds=("api",))
    assert la.search("scilog post", k=5, db_path=db, kinds=("scilog",))


def test_stopwords_are_not_searched():
    assert la._fts_query("How do I do a mesh scan?") == '"mesh"* OR "scan"*'
    assert la._fts_query("how do I") == ""


# -- configuration -------------------------------------------------------------------


def test_api_key_order(tmp_path, monkeypatch):
    monkeypatch.setattr(ei, "KEY_PATH", tmp_path / "ei_api_key")
    monkeypatch.setattr(ei, "_gopass_key", lambda: None)
    monkeypatch.setattr(ei.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("ECO_EI_API_KEY", raising=False)
    assert ei.api_key() == (None, None)

    (tmp_path / ".continue").mkdir()
    (tmp_path / ".continue" / "config.yaml").write_text(
        "models:\n"
        "  - {name: other, apiBase: 'https://elsewhere/api', apiKey: sk-wrong}\n"
        "  - {name: psi, apiBase: 'https://ai.psi.ch/api', apiKey: sk-continue}\n"
    )
    pytest.importorskip("yaml")
    assert ei.api_key() == ("sk-continue", "~/.continue/config.yaml")

    monkeypatch.setattr(ei, "_gopass_key", lambda: "sk-gopass")
    assert ei.api_key()[0] == "sk-gopass"

    (tmp_path / "ei_api_key").write_text("sk-file\n")
    (tmp_path / "ei_api_key").chmod(0o600)
    assert ei.api_key()[0] == "sk-file"

    monkeypatch.setenv("ECO_EI_API_KEY", "sk-env")
    assert ei.api_key() == ("sk-env", "$ECO_EI_API_KEY")


def test_config_file_is_created_and_merged(tmp_path):
    path = tmp_path / "ei.json"
    assert ei.load_config(path)["model"] == ei.DEFAULT_CONFIG["model"]
    assert json.loads(path.read_text()) == ei.DEFAULT_CONFIG
    path.write_text(json.dumps({"model": "other", "hits": {"api": 0}}))
    cfg = ei.load_config(path)
    assert cfg["model"] == "other" and cfg["hits"]["api"] == 0 and cfg["hits"]["doc"] == 8


# -- namespace context --------------------------------------------------------------


def test_a_former_default_in_the_config_file_follows_the_new_one(tmp_path):
    path = tmp_path / "ei.json"
    path.write_text(json.dumps({"wait_animations": 0.25, "model": "mine"}))
    cfg = ei.load_config(path)
    assert cfg["wait_animations"] == ei.DEFAULT_CONFIG["wait_animations"] and cfg["model"] == "mine"
    path.write_text(json.dumps({"wait_animations": 0.1}))  # chosen: kept
    assert ei.load_config(path)["wait_animations"] == 0.1


def test_namespace_info_never_touches_lazy_components():
    info = ei.NamespaceInfo(_FakeNamespace())
    assert info.entries() == [
        ("att", "AttenuatorAramis", "eco.xoptics.attenuator_aramis", "lazy"),
        ("broken", "Thing", "", "failed"),
        ("mono", "DoubleCrystalMono", "eco.xoptics.dcm_new", ""),
    ]
    assert info.expansions("set the attenuator transmission") == ["att"]
    assert info.expansions("change the monochromator energy") == ["mono"]
    text = info.text("what is in mono?")
    assert "att: AttenuatorAramis [lazy]" in text and "broken: Thing [failed]" in text
    assert "Components of mono:\nenergy: _Leaf (adjustable)" in text
    assert "not_a_component" not in text


# -- asking --------------------------------------------------------------------------


def test_ask_builds_context_and_keeps_follow_ups(tmp_path):
    backend = _FakeBackend()
    a = _assistant(tmp_path, backend, _FakeNamespace())
    pieces = []
    ans = a.ask("how do I set the attenuator transmission?", on_delta=pieces.append, report=None)
    assert "".join(pieces) == backend.reply == ans.text
    assert ans.code == "att.set_transmission(0.1)"
    system, user = backend.calls[0][0]["content"], backend.calls[0][-1]["content"]
    assert "Never invent device names" in system
    assert "att: AttenuatorAramis [lazy]" in user
    assert "(ok) >>> att.set_transmission(0.1)" in user
    assert "[api " in user and user.endswith("Question: how do I set the attenuator transmission?")

    a.ask("and for 20%?", report=None)
    msgs = backend.calls[1]
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "user"]
    assert msgs[1]["content"] == "how do I set the attenuator transmission?"
    # the follow-up alone has no searchable word; the previous question's do
    assert "att.set_transmission(0.1)" in msgs[-1]["content"]

    a.ask("something new", new=True, report=None)
    assert len(backend.calls[2]) == 2


def test_search_only_and_no_key(tmp_path, monkeypatch):
    backend = _FakeBackend()
    a = _assistant(tmp_path, backend)
    a.ask("attenuator transmission", report=None)
    ans = a.ask("mesh scan", search_only=True, report=None)
    assert len(backend.calls) == 1 and ans.model == ""
    assert "[doc scanning.md > Mesh]" in ans.text
    assert a.last.code == "att.set_transmission(0.1)"  # --paste still has the model's answer

    monkeypatch.setattr(ei, "api_key", lambda base_url=None: (None, None))
    (tmp_path / "b").mkdir()
    b = _assistant(tmp_path / "b", None)
    reports = []
    ans = b.ask("mesh scan", report=reports.append)
    assert "no API key" in reports[-1] and "scans.scan" in ans.text


def test_items_know_where_they_are_and_show_their_context(tmp_path):
    db = _index(tmp_path)
    cmd = la.search("set_transmission", k=1, db_path=db, kinds=("command",))[0]
    assert cmd.location().endswith("20261020_090000_console_aaaa.jsonl:2")
    text = la.item_context(cmd, db_path=db)
    assert "> " in text and "att.set_transmission(0.1)" in text and "-> done" in text
    doc = la.search("mesh", k=1, db_path=db, kinds=("doc",))[0]
    assert doc.location().endswith("scanning.md:3")
    assert "## Mesh" in la.item_context(doc, db_path=db)
    api = {h.context: h for h in la.search("attenuator transmission", k=10, db_path=db, kinds=("api",))}
    assert api["eco.attenuator.AttenuatorAramis"].location().endswith("attenuator.py:2")
    method = api["eco.attenuator.AttenuatorAramis.set_transmission"]
    assert method.location().endswith("attenuator.py:6")
    assert la.item_context(method, db_path=db).splitlines()[3].startswith("    def set_transmission")


def test_locations_become_terminal_hyperlinks(tmp_path, monkeypatch):
    import socket
    import sys

    host = socket.gethostname()
    assert ei._url("/sf/a b/x.py:12") == f"file://{host}/sf/a%20b/x.py"
    assert ei._url("https://scilog.psi.ch/logbooks/x/dashboard") == "https://scilog.psi.ch/logbooks/x/dashboard"
    assert ei._shown("/sf/x.py:12", True) == f"\x1b]8;;file://{host}/sf/x.py\x1b\\/sf/x.py:12\x1b]8;;\x1b\\"
    assert ei._shown("/sf/x.py:12", False) == "/sf/x.py:12"

    class Tty:
        def isatty(self):
            return True

    monkeypatch.setattr(sys, "__stdout__", Tty())
    monkeypatch.delenv("ECO_NO_HYPERLINKS", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    assert ei.terminal_links()
    monkeypatch.setenv("ECO_NO_HYPERLINKS", "1")
    assert not ei.terminal_links()
    monkeypatch.delenv("ECO_NO_HYPERLINKS")
    monkeypatch.setenv("TERM", "dumb")
    assert not ei.terminal_links()

    db = _index(tmp_path)
    doc = la.search("mesh", k=1, db_path=db, kinds=("doc",))[0]
    ans = ei.Answer("q", "see [doc scanning.md > Mesh]", [doc], "m")
    assert "\x1b]8;;file://" in ei.source_list(ans, links=True) and "\x1b" not in ei.source_list(ans)
    assert "\x1b" not in ei.source_list(ans, markdown=True)


def test_scilog_is_indexed_by_default_when_it_can_be_read(tmp_path, monkeypatch):
    import eco.logs_scilog as ls
    from test_logs_scilog import _reader

    a = _assistant(tmp_path)
    a.config["scilog_default"] = {"location": "bernina"}
    reports = []
    monkeypatch.setattr(ls, "reader", lambda **kw: (_ for _ in ()).throw(ls.TokenError("none")))
    a._refresh_scilog(reports.append)
    a._refresh_scilog(reports.append)
    assert reports == ["eco.ei: SciLog is not searched: no SciLog token here (`%ei --scilog-token` tells how to add one)"]

    reader, _ = _reader()
    monkeypatch.setattr(ls, "reader", lambda **kw: reader)
    reports.clear()
    a._refresh_scilog(reports.append)
    assert "first time" in reports[0] and reports[1] == "eco.ei: 3 SciLog posts from 2 logbooks indexed"
    assert la.search("freespace", k=1, db_path=a.db_path, kinds=("scilog",))
    a._refresh_scilog(reports.append)
    assert len(reports) == 2  # quiet once it is there
    a.config["scilog_default"] = None
    ls.save_selection({"name": "instrument"}, a.db_path)  # a choice wins over the default
    a._refresh_scilog(reports.append)
    assert ls.indexed_logbooks(a.db_path) == {"lb1", "lb2"}


def test_an_answer_lists_what_it_cites(tmp_path):
    db = _index(tmp_path)
    doc = la.search("mesh", k=1, db_path=db, kinds=("doc",))[0]
    cmd = la.search("set_transmission", k=1, db_path=db, kinds=("command",))[0]
    ans = ei.Answer("q", "A mesh scan, see [doc scanning.md > Mesh].", [cmd, doc], "m")
    assert ans.cited == [doc]
    text = ei.source_list(ans)
    assert "[1] [doc scanning.md > Mesh]\n      " in text and text.endswith("scanning.md:3")
    md = ei.source_list(ans, markdown=True)
    assert "1. [doc scanning.md > Mesh] -- [" in md and "(file://" in md
    assert ei.Answer("q", "nothing cited", [cmd, doc], "m").cited == []
    assert ei.Answer("q", "as in [doc scanning.md]", [cmd, doc], "m").cited == [doc]  # the short forms models write
    post = la.Hit("scilog", "a post", "ann [lb]", "ok", "", time.mktime((2026, 5, 8, 12, 0, 0, 0, 0, -1)), "scilog lb", 1.0, "scilog:lb1:s1")
    assert ei.Answer("q", "used in the logbook [scilog 2026-05-08]", [cmd, post], "m").cited == [post]
    assert ei.Answer("q", "listing", [cmd, doc], "").cited == [cmd, doc]  # search only: all of them


def test_without_a_key_it_searches_and_says_so_once(tmp_path, monkeypatch):
    lookups = []
    monkeypatch.setattr(ei, "api_key", lambda base_url=None: lookups.append(1) or (None, None))
    a = _assistant(tmp_path, None)
    reports = []
    for _ in range(3):
        ans = a.ask("mesh scan", report=reports.append)
        assert ans.model == "" and "scans.scan" in ans.text
    assert "Get one at https://ai.psi.ch" in reports[0]
    assert reports[1:] == [ei.NO_KEY_SHORT, ei.NO_KEY_SHORT]
    assert len(lookups) == 1  # not looked up again for every question
    assert a.backend(recheck=True) is None and len(lookups) == 2


def test_without_a_key_it_asks_before_the_first_long_indexing(tmp_path, monkeypatch):
    monkeypatch.setattr(ei, "api_key", lambda base_url=None: (None, None))
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "scanning.md").write_text("# Scanning\n\nscans.scan((mot1, 0, 1, 10)) is a mesh scan.\n")
    builds, real_build = [], la.build_index

    def build_index(db_path, **kw):
        builds.append(db_path)
        return real_build(db_path=db_path, doc_dirs=(docs,))

    monkeypatch.setattr(la, "build_index", build_index)
    a = ei.Assistant(None, config=_config(), backend=None, db_path=tmp_path / "new.sqlite")
    asked, reports = [], []
    ans = a.ask("mesh scan", report=reports.append, confirm=lambda steps: asked.append(steps) or False)
    assert asked == [[("docs, eco source and command history", 90)]]
    assert not builds and ans.text == ei.NOT_INDEXED and not ans.hits
    assert "Get one at https://ai.psi.ch" in reports[0] and reports[1] == ei.SEARCH_HELP
    assert len(reports) == 2  # nothing indexed: the answer itself says how to build it
    ans = a.ask("mesh scan", report=reports.append, confirm=lambda steps: asked.append(steps) or True)
    assert len(asked) == 1 and not builds  # asked once per session

    a.refresh_index(force=True, report=None)  # %ei --index
    ans = a.ask("mesh scan", report=None)
    assert builds and "scans.scan" in ans.text
    builds.clear()
    a.rebuild_index(report=None)  # %ei --rebuild: removed and built again
    assert builds and a.ask("mesh scan", report=None).hits

    b = ei.Assistant(None, config=_config(), backend=None, db_path=tmp_path / "other.sqlite")
    reports.clear()
    ans = b.ask("mesh scan", report=reports.append, confirm=lambda steps: True)
    assert "scans.scan" in ans.text and ei.SEARCH_HELP in reports  # the syntax while it indexes
    assert reports.count(ei.NO_KEY_SHORT) == 0  # the key how-to was given just before

    with_key = ei.Assistant(None, config=_config(), backend=_FakeBackend(), db_path=tmp_path / "k.sqlite")
    with_key.ask("mesh scan", report=None, confirm=lambda steps: pytest.fail("a model answers: no question"))


def test_eco_no_ei_disables_the_magic(monkeypatch):
    shell = _Shell()
    monkeypatch.setenv("ECO_NO_EI", "1")
    assert not ei.enabled()
    ei.register_magic(shell)
    assert shell.magics == {}
    monkeypatch.setenv("ECO_NO_EI", "0")
    ei.register_magic(shell)
    assert "ei" in shell.magics


def test_a_question_may_end_in_a_question_mark():
    """IPython would otherwise show help on the question's last word."""
    pytest.importorskip("IPython")
    from IPython.core.inputtransformer2 import TransformerManager

    tm = TransformerManager()
    tm.cleanup_transforms.append(ei._question_mark_transform)
    code = tm.transform_cell("%ei how to see the fel energy?\n")
    assert code.strip() == "get_ipython().run_line_magic('ei', 'how to see the fel energy?')"
    # without %ei, or without the `?`, IPython's own handling is untouched
    assert "pinfo" in tm.transform_cell("energy?\n")
    assert tm.transform_cell("%ei the fel energy\n").strip() == "get_ipython().run_line_magic('ei', 'the fel energy')"
    assert ei._question_mark_transform(["%eiffel?\n"]) == ["%eiffel?\n"]
    cell = ["%%ei\n", "why?\n"]
    assert ei._question_mark_transform(cell) == cell


def test_register_magic_installs_the_transform_once():
    shell = _Shell()
    shell.input_transformers_cleanup = []
    ei.register_magic(shell)
    ei.register_magic(shell)
    assert shell.input_transformers_cleanup == [ei._question_mark_transform, ei._prose_transform]


# -- the HTTP backend ---------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    requests = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = json.dumps({"data": [{"id": "m1"}, {"id": "m2"}]}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append((self.headers.get("Authorization"), body))
        self.send_response(200)
        self.end_headers()
        if not body.get("stream"):
            self.wfile.write(json.dumps({"choices": [{"message": {"content": "plain"}}]}).encode())
            return
        deltas = [{"role": "assistant", "content": ""}, {"reasoning": "thinking..."}, {"content": "Hel"}, {"content": "lo"}]
        for d in deltas:
            self.wfile.write(f"data: {json.dumps({'choices': [{'delta': d}]})}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


def test_openai_backend_streams_and_drops_reasoning():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        b = la.OpenAICompatibleBackend(
            f"http://127.0.0.1:{server.server_port}/api/", "m1", api_key="sk-x",
            options={"chat_template_kwargs": {"enable_thinking": False}},
        )
        assert b.models() == ["m1", "m2"]
        pieces = []
        assert b.chat([{"role": "user", "content": "hi"}], on_delta=pieces.append) == "Hello"
        assert pieces == ["Hel", "lo"]
        assert b.complete("hi") == "plain"
        auth, body = _Handler.requests[0]
        assert auth == "Bearer sk-x" and body["stream"] is True
        assert body["chat_template_kwargs"] == {"enable_thinking": False} and body["model"] == "m1"
    finally:
        server.shutdown()


# -- %ei ---------------------------------------------------------------------------


class _Shell:
    def __init__(self, namespace=None):
        self.user_ns = {"namespace": namespace}
        self.next_input = None
        self.magics = {}

    def set_next_input(self, text):
        self.next_input = text

    def register_magic_function(self, fn, magic_kind, magic_name):
        self.magics[magic_name] = (fn, magic_kind)


def test_magic(tmp_path, monkeypatch, capsys):
    pytest.importorskip("IPython")
    import IPython

    shell = _Shell()
    ei.register_magic(shell)
    assert shell.magics["ei"] == (ei.ei_magic, "line_cell")
    monkeypatch.setattr(IPython, "get_ipython", lambda: shell)
    backend = _FakeBackend()
    a = _assistant(tmp_path, backend)
    monkeypatch.setitem(ei._assistants, id(None), a)

    assert ei.ei_magic("--paste") is None
    assert "no code" in capsys.readouterr().out
    assert ei.ei_magic("how do I set the attenuator transmission?") is None  # no Out[] echo
    out = capsys.readouterr().out
    assert "att.set_transmission(0.1)" in out and "%ei --paste" in out
    assert len(repr(a.last)) < 200
    ei.ei_magic("--paste")
    assert shell.next_input == "att.set_transmission(0.1)"

    ei.ei_magic("-s mesh scan")
    out = capsys.readouterr().out
    n = re.search(r"\[(\d+)\] \[doc scanning.md > Mesh\]", out).group(1)
    assert "scanning.md:3" in out and len(backend.calls) == 1
    ei.ei_magic(f"--open {n}")
    assert "## Mesh" in capsys.readouterr().out
    ei.ei_magic("--open 99")
    assert "%ei --open N, N from 1 to" in capsys.readouterr().out
    ei.ei_magic("-m other-model")
    assert a.model == "other-model"
    ei.ei_magic("-n", cell="a question\nover two lines")
    assert backend.calls[-1][-1]["content"].endswith("Question: a question\nover two lines")
    assert len(backend.calls[-1]) == 2
    ei.ei_magic("--bad att")
    ei.ei_magic("")
    assert "model other-model" in capsys.readouterr().out

    monkeypatch.setattr(ei, "api_key", lambda base_url=None: (None, None))
    a._backend = None
    ei.ei_magic("--key")
    assert "no API key" in capsys.readouterr().out
    ei.ei_magic("")
    out = capsys.readouterr().out
    assert "MISSING -- search only" in out and "Get one at https://ai.psi.ch" in out


# -- notes on paper -------------------------------------------------------------------


def test_to_pil_accepts_camera_frames():
    np = pytest.importorskip("numpy")
    pytest.importorskip("PIL")
    from eco import logs_sources as ls

    frame = np.linspace(-5.0, 1000.0, 12 * 8).reshape(8, 12)  # float, any range
    img = ls.to_pil(frame)
    assert img.size == (12, 8) and img.mode == "L" and img.getextrema() == (0, 255)
    rgb = ls.to_pil(np.zeros((4, 6, 3), dtype=np.uint8))
    assert rgb.mode == "RGB" and ls.to_pil(rgb) is rgb


def test_vision_transcriber_sends_a_scaled_image():
    pytest.importorskip("PIL")
    from PIL import Image

    from eco import logs_sources as ls

    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            seen.append((self.headers.get("Authorization"), json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"choices": [{"message": {"content": "14.10.26 shift notes"}}]}).encode())

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        t = ls.VisionTranscriber(f"http://127.0.0.1:{server.server_port}/api", "vl", api_key="sk-x",
                                 max_side=400, options={"chat_template_kwargs": {"enable_thinking": False}})
        assert t(Image.new("RGB", (4000, 3000), "white")) == "14.10.26 shift notes"
    finally:
        server.shutdown()
    auth, body = seen[0]
    assert auth == "Bearer sk-x" and body["model"] == "vl" and body["chat_template_kwargs"]
    text, image = body["messages"][0]["content"]
    assert "verbatim" in text["text"] and "FIGURE:" in text["text"]
    import base64
    import io

    sent = Image.open(io.BytesIO(base64.b64decode(image["image_url"]["url"].split(",", 1)[1])))
    assert sent.size == (400, 300)


def _pdf(tmp_path, with_text):
    pytest.importorskip("PIL")
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (600, 200), "white")
    ImageDraw.Draw(img).text((20, 80), "a scanned page", fill="black")
    if not with_text:
        path = tmp_path / "scan.pdf"
        img.save(path)  # image only: no text layer
        return path
    mpl = pytest.importorskip("matplotlib")
    mpl.use("Agg")
    import matplotlib.pyplot as plt

    fig = plt.figure(figsize=(4, 2))
    fig.text(0.1, 0.5, "29.10.2026 att.set_transmission(0.2) worked")
    path = tmp_path / "typed.pdf"
    fig.savefig(path)
    plt.close(fig)
    return path


def test_pdfs_without_pypdf_use_poppler(tmp_path, monkeypatch):
    import shutil
    import sys

    from eco import logs_sources as ls

    if not (shutil.which("pdftotext") and shutil.which("pdftoppm")):
        pytest.skip("poppler not installed")
    monkeypatch.setitem(sys.modules, "pypdf", None)  # import fails: the fallback is tested
    monkeypatch.setitem(sys.modules, "pypdfium2", None)
    text, note = ls.document_text(_pdf(tmp_path, True))
    assert "att.set_transmission(0.2)" in text and note == ""
    scanned = _pdf(tmp_path, False)
    assert ls.document_text(scanned) == ("", "PDF has no text layer and no OCR configured")
    pages = []
    text, note = ls.document_text(scanned, ocr=lambda img: pages.append(img.size) or "page text")
    assert (text, note) == ("page text", "OCR") and len(pages) == 1


class _FakeTranscriber:
    def __init__(self, text="29.10.2026\nlxt scan, t0 at 1.37 ps\natt.set_transmission(0.05)"):
        self.text, self.images = text, []

    def __call__(self, image):
        self.images.append(image.size)
        return self.text


def test_scan_image_keeps_transcribes_and_indexes(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")
    a = _assistant(tmp_path, _FakeBackend())
    a.config["scan_dir"] = str(tmp_path / "scans")
    fake = _FakeTranscriber()
    monkeypatch.setattr(a, "transcriber", lambda: fake)
    path, text = a.scan_image(np.zeros((30, 40)), label="cam north", report=None)
    assert path.parent == tmp_path / "scans" and path.name.endswith("_cam_north.png") and path.exists()
    assert (path.parent.stat().st_mode & 0o777) == 0o700
    assert text == fake.text and fake.images == [(40, 30)]
    notes = la.search("t0 lxt", k=5, db_path=a.db_path, kinds=("note",))
    assert notes and "1.37 ps" in notes[0].text
    cmds = la.search("transmission", k=5, db_path=a.db_path, kinds=("note_command",))
    assert [h.text for h in cmds] == ["att.set_transmission(0.05)"]
    assert time_of(cmds[0]) == "2026-10-29"  # dated by what is written on it


def time_of(hit):
    import time as _time

    return _time.strftime("%Y-%m-%d", _time.localtime(hit.t))


def test_scanning_needs_a_model(tmp_path, monkeypatch, capsys):
    pytest.importorskip("IPython")
    import IPython

    monkeypatch.setattr(ei, "api_key", lambda base_url=None: (None, None))
    a = _assistant(tmp_path, None)
    a.config["scan_dir"] = str(tmp_path / "scans")
    with pytest.raises(ei.NoModel):
        a.scan_image(b"not even an image")
    with pytest.raises(ei.NoModel):
        a.scan([tmp_path])
    assert not (tmp_path / "scans").exists()  # nothing written without a model

    shell = _Shell()
    monkeypatch.setattr(IPython, "get_ipython", lambda: shell)
    monkeypatch.setitem(ei._assistants, id(None), a)
    for opt in ("--scan x.png", "--scan-image img", "--webcam"):
        ei.ei_magic(opt)
        assert "needs the model" in capsys.readouterr().out


def test_scan_magic_with_a_model(tmp_path, monkeypatch, capsys):
    pytest.importorskip("IPython")
    pytest.importorskip("PIL")
    import IPython
    from PIL import Image

    a = _assistant(tmp_path, _FakeBackend())
    a.config["scan_dir"] = str(tmp_path / "scans")
    fake = _FakeTranscriber("whiteboard: KB bender drift ~3 um/h")
    monkeypatch.setattr(a, "transcriber", lambda: fake)
    shell = _Shell()
    shell.user_ns["img"] = Image.new("L", (50, 20))
    monkeypatch.setattr(IPython, "get_ipython", lambda: shell)
    monkeypatch.setitem(ei._assistants, id(None), a)

    ei.ei_magic("--scan-image img")
    assert "drift ~3 um/h" in capsys.readouterr().out
    ei.ei_magic("--scan-image nothing")
    assert "no variable 'nothing'" in capsys.readouterr().out

    photos = tmp_path / "photos"
    photos.mkdir()
    Image.new("RGB", (80, 60)).save(photos / "page1.jpg")
    (photos / "typed.txt").write_text("plain notes")
    ei.ei_magic(f"--scan {photos}")
    out = capsys.readouterr().out
    assert "2 files indexed, 1 pictures transcribed" in out and "KB bender" in out


# -- Ctrl-C while a glow answer is written; lookups by default ----------------------------------


class _SlowBackend:
    """Writes `pieces` words, one every `delay` s, and ends early when told to stop."""

    def __init__(self, pieces=40, delay=0.05):
        self.pieces, self.delay = pieces, delay

    def chat(self, messages, on_delta=None, stop=None):
        out = []
        for i in range(self.pieces):
            if stop is not None and stop.is_set():
                break
            piece = f"w{i} "
            out.append(piece)
            if on_delta:
                on_delta(piece)
            time.sleep(self.delay)
        return "".join(out)


def _glow_terminal(monkeypatch):
    """As if in a terminal with glow: the answer is collected for rendering, previewed meanwhile."""
    from eco import ei_wait

    rendered = []
    monkeypatch.setitem(ei.DEFAULT_CONFIG, "render", "glow")  # rich is the default
    monkeypatch.setattr(ei_wait, "in_terminal", lambda out=None: True)
    monkeypatch.setattr(ei, "glow_path", lambda: "/usr/bin/true")
    monkeypatch.setattr(ei, "_render", lambda config, out, text: rendered.append(text) or True)
    return rendered


def _ctrl_c_after(*seconds):
    import _thread

    for s in seconds:
        threading.Timer(s, _thread.interrupt_main).start()


def test_the_answer_streams_in_full_then_glow_shows_it_in_place(tmp_path, monkeypatch, capsys):
    rendered = _glow_terminal(monkeypatch)
    a = _assistant(tmp_path, _SlowBackend(pieces=30, delay=0.005))
    a.config["wait_animations"] = 0
    ei._print_answer(a, "how do I set the attenuator?", tools=False)
    out = capsys.readouterr().out
    assert "w0 w1" in out and "w29" in out  # all of it, as it came: no preview box
    assert rendered == [a.last.text]  # then rendered by glow ...
    assert re.search(r"w29 \n\x1b\[\d+A\r\x1b\[J", out)  # ... in the place of the streamed text


def test_glow_is_skipped_when_something_was_printed_in_between(tmp_path, monkeypatch, capsys):
    rendered = _glow_terminal(monkeypatch)
    from eco import ei_wait

    printer = ei_wait.StreamPrinter(io.StringIO())
    printer.write("one\n")
    printer.clean = False
    assert printer.erase() is False and rendered == []


def test_ctrl_c_stops_the_answer(tmp_path, monkeypatch, capsys):
    rendered = _glow_terminal(monkeypatch)
    a = _assistant(tmp_path, _SlowBackend(pieces=200))
    a.config["wait_animations"] = 0
    t0 = time.time()
    _ctrl_c_after(0.5)
    ei._print_answer(a, "how do I set the attenuator?", tools=False)
    out = capsys.readouterr().out
    assert time.time() - t0 < 4  # 200 pieces would take 10 s
    assert "w0" in out and "w199" not in out and "stopped" in out and rendered == []


def test_lookups_are_the_default_and_q_answers_without(tmp_path, monkeypatch):
    assert ei.DEFAULT_CONFIG["tools"] is True
    seen = []
    monkeypatch.setattr(ei, "_print_answer", lambda asst, q, **kw: seen.append((q, kw)))
    a = _assistant(tmp_path, _FakeBackend())
    monkeypatch.setattr(ei, "assistant", lambda namespace=None: a)
    ei.ei_magic("-q how do I set the attenuator?")
    ei.ei_magic("--no-tools how do I set the attenuator?")
    ei.ei_magic("how do I set the attenuator?")
    assert seen[0] == ("how do I set the attenuator?", {"tools": False}) and seen[1][1] == {"tools": False}
    assert seen[2] == ("how do I set the attenuator?", {})  # config "tools" (true) decides


# -- background index refresh -------------------------------------------------------


def _counting_assistant(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "scanning.md").write_text("# Scanning\n\nscans.scan((mot1, 0, 1, 10)) is a mesh scan.\n")
    builds, real_build = [], la.build_index

    def build_index(db_path, **kw):
        builds.append(db_path)
        return real_build(db_path=db_path, doc_dirs=(docs,))

    monkeypatch.setattr(la, "build_index", build_index)
    a = ei.Assistant(None, config=_config(), backend=None, db_path=tmp_path / "bg.sqlite")
    a._no_key_until = float("inf")  # no model: an API key on this machine must not be used
    a.refresh_index(force=True, report=None)
    builds.clear()
    return a, builds


def test_background_interval_overrides_the_reindex_throttle(tmp_path, monkeypatch):
    a, builds = _counting_assistant(tmp_path, monkeypatch)
    assert a.refresh_index(report=None) is None and not builds  # just indexed: throttled
    assert a.refresh_index(report=None, interval=0) is not None and len(builds) == 1


def test_a_busy_index_is_not_waited_for(tmp_path, monkeypatch):
    a, builds = _counting_assistant(tmp_path, monkeypatch)
    with a._index_lock:  # the background refresh is running
        t0 = time.time()
        assert a.refresh_index(report=None, wait=False, interval=0) is None
        ans = a.ask("mesh scan", report=None)  # searches the index as it is
        assert time.time() - t0 < 5 and "scans.scan" in ans.text
    assert not builds


def test_background_refresh_updates_the_index_and_can_be_switched_off(tmp_path, monkeypatch):
    a, builds = _counting_assistant(tmp_path, monkeypatch)
    monkeypatch.setattr(ei, "assistant", lambda namespace=None: a)
    monkeypatch.setitem(ei._background, "thread", None)
    assert ei.start_background_refresh(None, delay=0) is None and not builds  # off by the fixture's variable
    monkeypatch.delenv("ECO_EI_BACKGROUND")
    thread = ei.start_background_refresh(None, delay=0)
    assert thread is not None and thread.daemon
    assert ei.start_background_refresh(None, delay=0) is thread  # idempotent
    for _ in range(100):
        if builds:
            break
        time.sleep(0.05)
    assert builds


def test_background_refresh_does_not_start_the_first_indexing(tmp_path, monkeypatch):
    a, builds = _counting_assistant(tmp_path, monkeypatch)
    a.db_path = tmp_path / "none.sqlite"  # no index yet
    monkeypatch.setattr(ei, "assistant", lambda namespace=None: a)
    monkeypatch.setitem(ei._background, "thread", None)
    ei.start_background_refresh(None, delay=0)
    time.sleep(0.5)
    assert not builds and not a.db_path.exists()


# -- magics, doubts, prose at the prompt, wishes (2026-12-14) -------------------------------


_QUEUE_HELP = "%queue [-q NAME] STATEMENT\n%queue -n N STATEMENT   append it N times\n  repeat_last   append the last task again"


def test_a_magic_the_question_names_comes_with_its_own_help(tmp_path, monkeypatch):
    a = _assistant(tmp_path, _FakeBackend())
    monkeypatch.setattr(a, "magics", lambda: {"queue": _QUEUE_HELP, "time": "time a statement", "ei": "ask eco"})
    for question in ("how to use queues?", "is there some magic to repeat a %queue entry?"):
        hits = a.magic_hits(question)
        assert [h.context for h in hits] == ["%queue"] and "repeat_last" in hits[0].text
    assert a.magic_hits("how much time does a scan take?") == []  # "time" is an everyday word ...
    assert [h.context for h in a.magic_hits("the %time magic")] == ["%time"]  # ... unless written as a magic
    a.ask("how do I use queues?", tools=False)
    context = a._backend.calls[-1][-1]["content"]
    assert "[magic %queue] (the magic's own help" in context and "append it N times" in context


def test_the_lookup_tools_find_magics_too(tmp_path, monkeypatch):
    from eco import ei_tools

    a = _assistant(tmp_path, _FakeBackend())
    monkeypatch.setattr(a, "magics", lambda: {"queue": _QUEUE_HELP})
    box = ei_tools.Toolbox(a)
    assert "repeat_last" in box.tool_describe("%queue") and "no magic %nope" in box.tool_describe("%nope")
    assert "[magic %queue]" in box.tool_search("queue repeat", where="magics")


def test_the_sessions_own_magics_are_read_from_ipython_not_its_builtins(tmp_path):
    from IPython.testing.globalipapp import get_ipython

    from eco.utilities import task_queue

    shell = get_ipython()
    task_queue.register_magics(shell)
    found = _assistant(tmp_path).magics()
    assert "repeat_last" in found["queue"] and found["q"] == found["queue"]
    assert "timeit" not in found and "pinfo" not in found  # IPython's own


def test_a_doubting_follow_up_searches_again_and_says_so(tmp_path, monkeypatch):
    a = _assistant(tmp_path, _FakeBackend("There is no such flag."))
    monkeypatch.setattr(a, "magics", lambda: {"queue": _QUEUE_HELP})
    a.ask("how do I queue the same scan several times?", tools=False)
    a.ask("isn't there some repeat option?", tools=False)
    last = a._backend.calls[-1][-1]["content"]
    assert "The user doubts your previous answer" in last and "[magic %queue]" in last
    a.ask("and with the attenuator?", tools=False)
    assert "doubts" not in a._backend.calls[-1][-1]["content"]


def test_the_rules_forbid_saying_that_something_does_not_exist_without_the_full_list():
    assert "Say that something does not exist" in ei.BASE_PROMPT


@pytest.mark.parametrize("line, prose", [
    ("hmm doesn't the queue magic have some repetitions?", True),
    ("how do I queue a scan twice", True),
    ("is there a way to see the fel energy?", True),
    ("scans.ascan(mot, 0, 1, 10, 100", False),  # code with a typo
    ("mv mot 5", False),  # a name the session knows: autocall, not prose
    ("ls -la /tmp", False),
    ("%queue status", False),
    ("x = 1", False),  # Python
    ("print hello world", False),  # no sentence words
    ("mono.energy?", False),
])
def test_prose_lines_are_told_from_code(line, prose):
    assert ei.looks_like_prose(line, names={"mv", "ls", "mono"}) is prose


def test_a_prose_line_goes_to_ei_which_asks_first(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ei, "load_config", lambda path=None: {"ask_on_syntax_error": "ask"})
    out = ei._prose_transform(["how do I queue a scan twice?\n"])
    assert out == ["get_ipython().run_line_magic('ei', '--from-prompt how do I queue a scan twice?')\n"]
    assert ei._prose_transform(["x = 1\n"]) == ["x = 1\n"]
    monkeypatch.setattr(ei, "load_config", lambda path=None: {"ask_on_syntax_error": False})
    assert ei._prose_transform(["how do I queue a scan twice?\n"]) == ["how do I queue a scan twice?\n"]

    a = _assistant(tmp_path, _FakeBackend())
    asked = []
    monkeypatch.setattr(ei, "_print_answer", lambda asst, q, **kw: asked.append(q))
    monkeypatch.setattr("builtins.input", lambda prompt="": "")  # Enter: yes
    ei._maybe_ask(a, None, "how do I queue a scan twice?")
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    with pytest.raises(SyntaxError):  # no: the error it would have been (shown by IPython in a session)
        ei._maybe_ask(a, None, "how do I queue a scan twice?")
    a.config["ask_on_syntax_error"] = "always"
    ei._maybe_ask(a, None, "isn't there a repeat?")
    assert asked == ["how do I queue a scan twice?", "isn't there a repeat?"]


def test_wish_records_the_last_question_and_answer(tmp_path, monkeypatch, capsys):
    shared = tmp_path / "shared"
    (shared / "wishes").mkdir(parents=True)
    a = _assistant(tmp_path, _FakeBackend("There is no such flag."))
    a.config["shared_dir"] = str(shared)
    monkeypatch.setattr(ei, "assistant", lambda namespace=None: a)
    a.ask("is there a %queue repeat flag?", tools=False)
    ei.ei_magic("--wish %queue -n N")
    ei.ei_magic("--wishes")
    out = capsys.readouterr().out
    assert "wish recorded" in out and ": %queue -n N" in out and "after: is there a %queue repeat flag?" in out
    (record,) = [json.loads(p.read_text()) for p in (shared / "wishes").glob("*.json")]
    assert record["answer"] == "There is no such flag."


def test_an_answer_saying_no_points_to_wish(tmp_path, monkeypatch, capsys):
    a = _assistant(tmp_path, _FakeBackend("No, there is no such flag."))
    ei._print_answer(a, "is there a repeat flag?", tools=False)
    assert "`%ei --wish WHAT`" in capsys.readouterr().out


def test_lines_are_styled_once_complete_and_never_get_wider():
    from eco import ei_wait

    state = type("S", (), {"code": False})()
    assert ei_wait.style_line("## Options", state) == "\x1b[1;35mOptions\x1b[0m"
    assert ei_wait.style_line("- use **repeat_last** or `%q`", state) == "• use \x1b[1mrepeat_last\x1b[22m or \x1b[36m%q\x1b[39m"
    ei_wait.style_line("```python", state)
    assert state.code and ei_wait.style_line("x = 1  # **not bold**", state) == "\x1b[36mx = 1  # **not bold**\x1b[0m"
    ei_wait.style_line("```", state)
    assert not state.code
    assert ei_wait.rows_of("x" * 81, 80) == 2 and ei_wait.rows_of("", 80) == 1


def test_a_streamed_line_is_redrawn_styled_over_all_its_rows():
    from eco import ei_wait

    out = io.StringIO()
    p = ei_wait.StreamPrinter(out, columns=lambda: 10)
    p.write("**bold** text that wraps")
    p.write(" around\nplain\n")
    text = out.getvalue()
    # 31 columns on a 10-wide terminal: 4 rows, so 3 up before the styled copy
    assert "\x1b[3A\r\x1b[J\x1b[1mbold\x1b[22m text that wraps around\n" in text
    assert text.endswith("plain\n") and p.rows == 5


# -- the side %ei takes: where it is asked from ------------------------------------------------


def test_in_doubt_an_eco_session_gets_eco_and_a_notebook_with_escape_gets_escape(tmp_path, monkeypatch):
    import sys
    import types

    backend = _FakeBackend()
    a = _assistant(tmp_path, backend, _FakeNamespace())
    a.config["origin"] = "auto"
    assert a.origin() == "eco"
    # the vote would say escape for this one (test_escape_questions_get_escape_context_...)
    assert a.topic("how do I digitize by delay bins?") is None
    # eco words too: one alone stays eco, two together are analysis
    assert a.topic("how do I set up the jungfrau detector for a scan?") is None
    assert a.topic("how do I make a histogram of the jungfrau images?") == "escape"
    # clear words switch from anywhere
    assert a.topic("how do I have several Array instances in one file?") == "escape"
    assert a.topic("can dask do this faster?") == "escape"
    a.ask("how do I set the attenuator transmission?", report=None)
    assert "Asked from an eco session" in backend.calls[-1][0]["content"]

    (tmp_path / "nb").mkdir()
    nb = _assistant(tmp_path / "nb", backend)  # no eco namespace
    nb.config["origin"] = "auto"
    assert nb.origin() is None
    nb.user_ns = {"esc": types.ModuleType("escape"), "x": 1}  # import escape as esc
    assert nb.origin() == "escape"
    assert nb.topic("how do I set the attenuator transmission?") == "escape"
    assert nb.topic("what does this jungfrau correction do?") == "escape"
    nb.ask("how do I set the attenuator transmission?", report=None)
    system = backend.calls[-1][0]["content"]
    assert "a session with escape loaded and no eco session" in system and "Answer for escape" in system

    Array = type("Array", (), {"__module__": "escape.array"})
    nb.user_ns = {"a": Array()}  # from escape import Array; a = ...
    assert nb.origin() == "escape"
    nb.user_ns = {"np": sys}
    assert nb.origin() is None  # neither: the matches vote, as before
    nb.config["origin"] = "eco"
    assert nb.origin() == "eco"


def test_the_saved_old_escape_words_follow_todays_default(tmp_path):
    path = tmp_path / "ei.json"
    path.write_text(json.dumps({"topics": {"escape": ei.FORMER_TOPICS["escape"]}}))
    assert "jungfrau" not in ei.load_config(path)["topics"]["escape"]["words"]
    mine = dict(ei.FORMER_TOPICS["escape"], words=["mine"])
    path.write_text(json.dumps({"topics": {"escape": mine}}))
    assert ei.load_config(path)["topics"]["escape"]["words"] == ["mine"]
