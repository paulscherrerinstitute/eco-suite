"""eco.ei_host: the host adapter -- a host with a few lines answers without eco, hosts
discovered through entry points merge (more specific last), eco's own host behaves as
%ei did before the adapter."""
import json
import types

import pytest

from _light_eco import ensure_eco_importable

ensure_eco_importable()

import eco.ei as ei
import eco.ei_eco as ee
import eco.ei_host as eh
import eco.logs_ask as la


@pytest.fixture(autouse=True)
def _fresh_default_host(monkeypatch):
    monkeypatch.setenv("ECO_EI_BACKGROUND", "0")
    eh._default["host"] = None
    yield
    eh._default["host"] = None


class _Devices(eh.Devices):
    def __init__(self, names):
        self.names = names

    def entries(self):
        return [(n, "Thing", "demo.things", "") for n in self.names]

    def named(self, question):
        return [(n, "Thing") for n in self.names if n in question.split()]

    def text(self, question="", max_lines=400):
        return "Namespace:\n" + "\n".join(self.names)


def _tool(name, answer):
    spec = {"type": "function", "function": {"name": name, "description": name,
                                              "parameters": {"type": "object", "properties": {}}}}
    return spec, lambda assistant, **kw: answer


class Base(eh.Host):
    name = "base"

    def devices(self, namespace):
        return _Devices(["a1"])

    def sources(self):
        return {"src_dirs": ["/base/src"], "doc_dirs": ["/base/docs"], "example_dirs": []}

    def extra_tools(self):
        return [_tool("where", "from base")]

    def secret(self, key):
        return "base-key"


class Specific(eh.Host):
    name = "specific"
    requires = ("base",)

    def devices(self, namespace):
        return _Devices(["s1", "s2"])

    def sources(self):
        return {"src_dirs": ["/spec/src", "/base/src"], "doc_dirs": [], "example_dirs": []}

    def extra_tools(self):
        return [_tool("where", "from specific"), _tool("more", "extra")]

    def system_prompt(self):
        return "specific prompt"


def test_default_host_has_nothing():
    h = eh.Host()
    assert h.devices(None).entries() == [] and h.pack_dirs() == () and h.static_devices() == []
    assert h.sources() == {"src_dirs": [], "doc_dirs": [], "example_dirs": []}
    assert h.extra_tools() == [] and h.secret("k") is None and h.system_prompt() is None
    assert h.storage_context("where") == "" and h.register_magics(object()) is None


def test_composite_merges_general_first_and_the_specific_wins():
    c = eh.CompositeHost([Base(), Specific()])
    assert c.name == "base+specific"
    assert [e[0] for e in c.devices(None).entries()] == ["a1", "s1", "s2"]
    assert c.devices(None).named("use s1 here") == [("s1", "Thing")]
    assert c.devices(None).text().count("Namespace:") == 2
    assert c.sources()["src_dirs"] == ["/base/src", "/spec/src"]  # added up, no duplicates
    tools = {spec["function"]["name"]: fn(None) for spec, fn in c.extra_tools()}
    assert tools == {"where": "from specific", "more": "extra"}  # a later tool replaces an earlier
    assert c.secret("k") == "base-key" and c.system_prompt() == "specific prompt"


def test_discovery_orders_by_requires_and_skips_broken_hosts(monkeypatch):
    class Broken:
        name = "broken"

        def load(self):
            raise ImportError("gone")

    points = [
        types.SimpleNamespace(name="specific", load=lambda: Specific),
        types.SimpleNamespace(name="base", load=lambda: Base),
        types.SimpleNamespace(name="broken", load=Broken().load),
    ]
    from importlib import metadata

    monkeypatch.setattr(metadata, "entry_points", lambda group=None: points)
    found = eh.discover()
    assert sorted(found) == ["base", "specific"]
    assert eh.ordered(found) == ["base", "specific"]
    assert eh.ordered({"x": type("X", (eh.Host,), {"requires": ("missing",)})}) == ["x"]
    host = eh.combine(found)
    assert [h.name for h in host.hosts] == ["base", "specific"]
    assert eh.combine({}).name == "host"


def test_eco_host_is_always_part_of_the_default_host(monkeypatch):
    from importlib import metadata

    monkeypatch.setattr(metadata, "entry_points", lambda group=None: [
        types.SimpleNamespace(name="base", load=lambda: Base)])
    host = eh.default_host(refresh=True)
    assert [h.name for h in host.hosts] == ["base", "eco"]  # eco after: the more specific wins
    monkeypatch.setattr(metadata, "entry_points", lambda group=None: [])
    assert isinstance(eh.default_host(refresh=True), ee.EcoHost)


def test_eco_host_keeps_what_ei_did_before(tmp_path):
    host = ee.EcoHost()
    assert host.pack_dirs() == (ei.PACKS_DIR, ei.USER_PACKS_DIR)
    assert {p["name"] for p in ei.load_packs(host.pack_dirs())} >= {"daq", "scans"}
    assert str(la.SRC_DIR) in map(str, host.sources()["src_dirs"])
    assert [spec["function"]["name"] for spec, _fn in host.extra_tools()] == ["storage"]
    cfg = json.loads(json.dumps(ei.DEFAULT_CONFIG))
    a = ei.Assistant(None, config=cfg, backend=None, db_path=tmp_path / "x.sqlite", host=host)
    assert isinstance(a.namespace, ei.NamespaceInfo)
    from eco import ei_tools

    names = [t["function"]["name"] for t in ei_tools.Toolbox(a).specs()]
    assert names == ["search", "describe", "check_code", "storage"]


def test_a_host_of_a_few_lines_runs_the_assistant_without_eco(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "demo.md").write_text("# Demo\n\nUse thing.move(3) to move the thing.\n")

    class Mini(eh.Host):
        name = "mini"

        def devices(self, namespace):
            return _Devices(["thing"])

        def sources(self):
            return {"src_dirs": [], "doc_dirs": [docs], "example_dirs": []}

        def system_prompt(self):
            return "You are the help assistant of mini."

        def extra_tools(self):
            return [_tool("ping", "pong")]

    cfg = json.loads(json.dumps(ei.DEFAULT_CONFIG))
    cfg.update(scilog_default=None, elog_logbooks=None, check_code=False, storage=False, reindex_interval=1e9)
    cfg["sources"] = {}  # not the configured checkouts (escape) of this machine
    a = ei.Assistant(None, config=cfg, backend=None, db_path=tmp_path / "m.sqlite", host=Mini())
    a._no_key_until = float("inf")  # no model: an API key on this machine must not be used
    assert a.index_sources()["doc_dirs"] == [docs] and a.index_sources()["src_dirs"] == []
    assert a.packs("how do I move the thing?") == []  # no packs: not eco's
    a.refresh_index(force=True, report=None)
    ans = a.ask("how to move the thing", report=None)
    assert "thing.move(3)" in ans.text
    from eco import ei_tools

    box = ei_tools.Toolbox(a)
    assert box.run("ping", "{}") == "pong" and "no tool 'nope'" in box.run("nope", "{}")
    assert "storage" not in [t["function"]["name"] for t in box.specs()]
    assert a.storage_context("where is the cable stored") == ""
