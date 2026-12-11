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

    monkeypatch.setattr(eh, "KNOWN_HOSTS", {})  # not escape from a checkout on PYTHONPATH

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


# -- the system prompt is composed from the hosts ----------------------------------


class _DuckEscape:
    """A host the way a package writes it without importing eco: no base class."""

    name = "escape"

    def prompt_intro(self):
        return "escape analyses runs."

    def pack_dirs(self):
        return ()


def test_a_duck_typed_host_gets_the_defaults_and_the_prompt_is_composed():
    duck = eh.adapt(_DuckEscape())
    assert duck.requires == () and duck.secret("k") is None and duck.prompt_rules() == []
    host = eh.combine({"escape": _DuckEscape, "eco": ee.EcoHost})
    assert [h.name for h in host.hosts] == ["escape", "eco"]  # eco requires escape: escape first
    prompt = ei.system_prompt(host)
    assert prompt.startswith("You are the help assistant of escape and eco.")
    assert prompt.index("escape analyses runs.") < prompt.index("eco is the Python experiment-control system")
    assert "[storage] rows" in prompt and "legacy" in prompt
    mini = ei.system_prompt(eh.Host())
    assert "Bernina" not in mini and "[storage]" not in mini  # nothing of eco in a bare host


def test_the_real_escape_host_when_escape_has_one():
    escape_host = pytest.importorskip("escape.ei_host")
    host = eh.combine({"escape": escape_host.EscapeHost, "eco": ee.EcoHost})
    dirs = [str(d) for d in host.pack_dirs()]
    assert dirs[0].endswith("ei_packs") and "escape" in dirs[0] and str(ei.PACKS_DIR) in dirs
    names = {p["name"] for p in ei.load_packs(host.pack_dirs())}
    assert {"analysis", "live", "scans", "daq"} <= names
    assert "escape (package escape-fel" in ei.system_prompt(host)


# -- ei: markers in docs and docstrings --------------------------------------------


def _marked_tree(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "scanning.md").write_text(
        "# Scanning\n\n## Mesh scans\n<!-- ei: preferred -->\nA mesh scan: scans.scan((m1, 0, 1, 10), (m2, 0, 1, 5)).\n\n"
        "## Old mesh scans\n<!-- ei: legacy -- use scans.scan -->\nA mesh scan: scans.meshscan(m1, 0, 1, 10, m2, 0, 1, 5).\n\n"
        "## Draft\n<!-- ei: skip -->\nA mesh scan idea nobody should read yet.\n")
    (docs / "old_guide.md").write_text("---\nei: legacy -- see scanning.md\n---\n# Old guide\n\nA mesh scan the old way.\n")
    (docs / "internal.md").write_text("---\nei: skip\n---\n# Internal\n\nA mesh scan on host secret-host-01.\n")
    pkg = tmp_path / "demo"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        'def new_mesh(a, b):\n    """A mesh scan over two axes.\n\n    ei: preferred\n    """\n\n'
        'def old_mesh(a, b):\n    """A mesh scan the old way.\n\n    ei: legacy -- use new_mesh\n    """\n\n'
        'def older_mesh(a, b):\n    """A mesh scan, older still.\n\n    .. deprecated:: 2.0\n       Use new_mesh.\n    """\n\n'
        'def hidden_mesh(a, b):\n    """A mesh scan for maintainers.\n\n    ei: skip\n    """\n\n'
        'class OldScanner:\n    """Scans meshes.\n\n    ei: legacy -- use new_mesh\n    """\n\n'
        '    def mesh(self, a):\n        """A mesh scan with the old scanner."""\n')
    return docs, pkg


def test_markers_are_read_from_docs_and_docstrings(tmp_path):
    docs, pkg = _marked_tree(tmp_path)
    chunks = {where.split(" > ")[1]: flags for where, _t, flags in la._doc_chunks_marked(docs / "scanning.md")}
    assert chunks == {"Mesh scans": "preferred", "Old mesh scans": "legacy: use scans.scan"}  # the draft is skipped
    assert [f for _w, _t, f in la._doc_chunks_marked(docs / "old_guide.md")] == ["legacy: see scanning.md"]
    assert la._doc_chunks_marked(docs / "internal.md") == []
    assert all("ei:" not in text for _w, text, _f in la._doc_chunks_marked(docs / "scanning.md"))
    api = {name.split(".", 1)[1]: (flags, text) for name, text, flags in la._api_chunks_marked(pkg / "__init__.py", pkg)}
    assert api["new_mesh"][0] == "preferred" and "ei:" not in api["new_mesh"][1]
    assert api["old_mesh"][0] == "legacy: use new_mesh"
    assert api["older_mesh"][0] == "legacy: Use new_mesh."
    assert "hidden_mesh" not in api
    assert api["OldScanner"][0] == api["OldScanner.mesh"][0] == "legacy: use new_mesh"  # a method inherits


def test_marked_items_rank_and_read_as_their_authors_say(tmp_path):
    docs, pkg = _marked_tree(tmp_path)
    db = tmp_path / "idx.sqlite"
    la.build_index(db_path=db, log_dir=tmp_path / "nologs", doc_dirs=(docs,), src_dirs=(pkg,))
    hits = la.search("mesh scan", k=20, db_path=db, kinds=("doc",))
    contexts = [h.context for h in hits]
    assert contexts[0] == "scanning.md > Mesh scans"
    assert contexts.index("scanning.md > Old mesh scans") > 0 and "internal.md > Internal" not in contexts
    assert not any("secret-host-01" in h.text or "nobody should read" in h.text for h in hits)
    api = la.search("mesh scan", k=20, db_path=db, kinds=("api",))
    assert api[0].context == "demo.new_mesh"
    cfg = json.loads(json.dumps(ei.DEFAULT_CONFIG))
    a = ei.Assistant(None, config=cfg, backend=None, db_path=db, host=eh.Host())
    by = {h.context: a.context_item(h) for h in hits + api}
    assert "(documentation, preferred: the maintainers' way to do this)" in by["scanning.md > Mesh scans"]
    assert "(documentation, legacy: do not propose; use scans.scan)" in by["scanning.md > Old mesh scans"]
    assert by["demo.old_mesh"].startswith("[api demo.old_mesh] (legacy: do not propose; use new_mesh)")
    assert "(documentation, legacy: do not propose; see scanning.md)" in by["old_guide.md > Old guide"]
