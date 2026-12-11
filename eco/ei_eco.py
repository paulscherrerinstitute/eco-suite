"""eco.ei_eco -- eco as a host of %ei (see eco.ei_host).

What is eco's in %ei, as one class: the Namespace as the device listing,
the knowledge packs (eco/ei_packs and ~/.eco/ei_packs), eco's source and
docs, the instrument definition for checking code outside a session, the
storage sheet with its tool, the gopass key lookup, the %storage magic, and
eco's part of the system prompt (INTRO, RULES). It builds on escape's host
(escape.ei_host), which comes first. How eco says which way is the
preferred one: docs/ei_hosts.md.
Registered as entry point "eco" in the group "expi.hosts".
"""

import contextlib
import io

from eco.ei_host import Host

STORAGE_TOOL = {
    "type": "function",
    "function": {
        "name": "storage",
        "description": "Where an item is kept at the beamline (cabinet and room), or what a cabinet (e.g. 'BC6') holds.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    },
}


def tool_storage(assistant, query):
    from eco.utilities import storage_locations

    st = storage_locations.load()
    loc, found = st.lookup(query)
    head = f"contents of {loc}:\n" if loc is not None else ""
    return (head + st.describe(found, limit=30)) if found else f"nothing in the storage sheet matches {query!r}"


INTRO = """\
eco is the Python experiment-control system of the Bernina beamline at \
SwissFEL (PSI). In an eco session the instrument's devices are top-level \
names (listed under "Namespace" below).

eco basics -- trust the context below over this summary where they differ:
- Everything is a Detector (has get_current_value()) or an Adjustable (also \
has set_target_value(value), which returns a Changer with .wait()/.stop()). \
Adjustables have spec-style shortcuts: obj.mv(v) (move and wait), \
obj.mvr(dv) (relative), obj.umv(v) (with progress), obj.wm() (where/read), \
obj.tweak(step).
- A device is an Assembly: a tree of Adjustables, Detectors and \
sub-Assemblies (`dev.child.grandchild`). dev.status(), dev.settings(), \
dev.get_tree(); typing the name shows its status.
- Scans are calls on `scans`, e.g. scans.ascan(adj, start, end, n_intervals, \
N_pulses), scans.dscan(...) (relative), scans.scan((adj, start, end, n), ...) \
for meshes and co-moving axes. queue=... appends a scan to a task queue \
(%queue magic) instead of running it.
- Namespace entries marked [lazy] are not initialised yet: they initialise on \
first use, which is fine to suggest.
- Data analysis is done with escape (package escape-fel, `import escape`), \
usually in a Jupyter notebook, not with eco devices. Context items tagged \
[api escape...], [doc escape: ...] and [example escape: ...] show its API and \
real usage; write analysis code in the style of those examples."""

RULES = [
    "[elog ...] items are the accelerator's logbook (SwissFEL commissioning: operation, shift handovers, "
    "problems and fixes). For a question about a time span (\"since yesterday\", \"last week\"), summarise "
    "what the logbook entries of that span report, in order, with their times and tags; no code needed.",
    "[storage] rows are the beamline's storage spreadsheet: answer where things are kept from them, "
    "with cabinet and room.",
]


class EcoHost(Host):
    name = "eco"
    #: escape's host (docs, packs, API of the analysis package) comes first;
    #: eco's, the more specific, wins where the two disagree
    requires = ("escape",)

    def prompt_intro(self):
        return INTRO

    def prompt_rules(self):
        return list(RULES)

    def devices(self, namespace):
        from eco import ei

        return ei.NamespaceInfo(namespace)

    def pack_dirs(self):
        from eco import ei

        return (ei.PACKS_DIR, ei.USER_PACKS_DIR)

    def sources(self):
        from eco import logs_ask

        return {"src_dirs": [logs_ask.SRC_DIR], "doc_dirs": [logs_ask.DOCS_DIR], "example_dirs": []}

    def static_devices(self):
        from eco import ei_check

        return ei_check.static_namespace()

    def storage_context(self, question):
        try:
            from eco.utilities import storage_locations

            return storage_locations.context_for(question)
        except Exception:
            return ""

    def extra_tools(self):
        return [(STORAGE_TOOL, tool_storage)]

    def secret(self, key):
        try:
            from eco.utilities.secrets_gopass import get_gopass_password

            with contextlib.redirect_stdout(io.StringIO()):  # it prints its failures
                return get_gopass_password(key, timeout=5)
        except Exception:
            return None

    def register_magics(self, shell):
        try:  # %storage: where things are kept (its own module; also cheap until used)
            from eco.utilities import storage_locations

            storage_locations.register_magic(shell)
        except Exception:
            pass
