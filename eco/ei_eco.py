"""eco.ei_eco -- eco as a host of %ei (see eco.ei_host).

What is eco's in %ei, as one class: the Namespace as the device listing,
the knowledge packs (eco/ei_packs and ~/.eco/ei_packs), eco's source and
docs, the instrument definition for checking code outside a session, the
storage sheet with its tool, the gopass key lookup and the %storage magic.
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


class EcoHost(Host):
    name = "eco"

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
