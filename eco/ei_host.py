"""eco.ei_host -- what a system tells %ei about itself (the host adapter).

%ei (expi, "experiment intelligence") answers questions about a system with
a search index, a model and a few read-only tools. What is specific to the
system is not in that machinery but in a *host*: a small class that says

  devices(namespace)  the session's devices (names, classes, state) and the
                      text that lists them for the model
  pack_dirs()         directories of knowledge packs: short guides that go
                      into the prompt as "current and authoritative"
  sources()           where the docs, the code and the examples are
  static_devices()    the devices as read from the instrument definition, to
                      check code outside a session (logbook posts)
  storage_context()   rows to add for questions the host can answer itself
  extra_tools()       tools only this system has: [(spec, function)]
  secret(key)         a secret (the model's API key) from the host's store
  prompt_intro()      a paragraph: what the system is, its main objects and
                      idioms (goes into the system prompt)
  prompt_rules()      rules only this system needs ("[storage] rows are ...")
  system_prompt()     the whole system prompt, replacing the composed one
                      (rarely needed)
  register_magics()   IPython magics of the host

A host class does not have to import this module: any class with `name`
and some of these methods works (missing ones get the neutral default), so
a package can ship its host without depending on eco or expi. escape does.

How a package says which of its ways is the preferred one -- knowledge
packs, `ei: preferred` / `ei: legacy` markers in docs and docstrings, the
ranking -- is described in docs/ei_hosts.md.

Every method has a neutral default, so a host overrides only what it has. A
Jupyter notebook that has only the escape package needs a host of a few
lines; the eco console gets eco's host and escape's together.

Discovery is by Python entry points, group "expi.hosts": a package that
wants to be known to %ei lists its host class in its pyproject.toml

    [project.entry-points."expi.hosts"]
    escape = "escape.ei_host:EscapeHost"

and %ei finds it when the package is installed, nothing to configure. A host
may say which others it builds on (`requires = ("escape",)`); those load
first, and when two hosts disagree the later one, the more specific, wins:
eco's pack of the same name replaces escape's, eco's devices come after
escape's. This is plain Python packaging: not MCP. (An MCP server for %ei
would be one more frontend on the same machinery, for clients outside
Python.)

Splitting %ei out of eco (into expi-core): the adapter is defined and used
here, eco's part is eco.ei_eco.EcoHost (including its part of the system
prompt), escape ships its own (escape.ei_host). No core file has moved yet.
"""

#: the entry-point group of the host classes
ENTRY_POINT_GROUP = "expi.hosts"


class Devices:
    """What %ei needs to know of a session's devices; this one has none."""

    def entries(self):
        """[(name, class name, module, state)] of the top-level names."""
        return []

    def expansions(self, question):
        """Names whose class or module matches a word of the question."""
        return []

    def named(self, question):
        """[(name, class name)] of names the question spells out."""
        return []

    def text(self, question="", max_lines=400):
        """The device listing for the prompt."""
        return ""


class Host:
    """A system %ei can be asked about. Subclass and override what it has."""

    #: what the system is called in messages
    name = "host"
    #: entry-point names of hosts this one builds on (loaded before it)
    requires = ()

    def devices(self, namespace):
        return Devices()

    def pack_dirs(self):
        """Directories of *.md knowledge packs, general ones first: a pack
        of the same name in a later directory replaces the earlier."""
        return ()

    def sources(self):
        """{"src_dirs": [...], "doc_dirs": [dir or (dir, label)], "example_dirs": [...]}:
        the code, docs and examples to index, besides the configured ones."""
        return {"src_dirs": [], "doc_dirs": [], "example_dirs": []}

    def static_devices(self):
        return []

    def storage_context(self, question):
        return ""

    def extra_tools(self):
        """[(spec, function)]: a tool in the OpenAI function format and its
        implementation, function(assistant, **arguments) -> text."""
        return []

    def secret(self, key):
        return None

    def prompt_intro(self):
        """A paragraph for the system prompt: what this system is, its main
        objects and idioms. Keep it short and general; details belong in
        docs and packs, where they are found when a question needs them."""
        return ""

    def prompt_rules(self):
        """[str]: rules for the model that only this system needs."""
        return []

    def system_prompt(self):
        """The whole system prompt, or None for the composed one."""
        return None

    def register_magics(self, shell):
        return None


#: what a host may define; a duck-typed host gets Host's default for the rest
HOST_METHODS = ("devices", "pack_dirs", "sources", "static_devices", "storage_context", "extra_tools",
                "secret", "prompt_intro", "prompt_rules", "system_prompt", "register_magics")


def adapt(obj):
    """A Host from any object with some of HOST_METHODS (a package's host
    class that does not import eco): the missing methods are Host's."""
    if isinstance(obj, Host):
        return obj
    import types

    for method in HOST_METHODS:
        if not callable(getattr(obj, method, None)):
            setattr(obj, method, types.MethodType(getattr(Host, method), obj))
    if not getattr(obj, "name", None):
        obj.name = type(obj).__name__
    if not hasattr(obj, "requires"):
        obj.requires = ()
    return obj


class MergedDevices(Devices):
    """The devices of several hosts, in order."""

    def __init__(self, parts):
        self.parts = list(parts)

    def entries(self):
        return [e for p in self.parts for e in p.entries()]

    def expansions(self, question):
        out = []
        for p in self.parts:
            out += [n for n in p.expansions(question) if n not in out]
        return out[:12]

    def named(self, question):
        return [n for p in self.parts for n in p.named(question)]

    def text(self, question="", max_lines=400):
        return "\n".join(t for t in (p.text(question, max_lines) for p in self.parts) if t)


class CompositeHost(Host):
    """Several hosts as one, general first: lists add up, a later pack of
    the same name, tool, secret or system prompt wins."""

    def __init__(self, hosts):
        self.hosts = list(hosts)
        self.name = "+".join(h.name for h in self.hosts)

    def devices(self, namespace):
        return MergedDevices(h.devices(namespace) for h in self.hosts)

    def pack_dirs(self):
        return tuple(d for h in self.hosts for d in h.pack_dirs())

    def sources(self):
        merged = {"src_dirs": [], "doc_dirs": [], "example_dirs": []}
        for h in self.hosts:
            for key, values in h.sources().items():
                merged.setdefault(key, [])
                merged[key] += [v for v in values if v not in merged[key]]
        return merged

    def static_devices(self):
        return [e for h in self.hosts for e in h.static_devices()]

    def storage_context(self, question):
        for h in reversed(self.hosts):
            text = h.storage_context(question)
            if text:
                return text
        return ""

    def extra_tools(self):
        tools = {}
        for h in self.hosts:
            for spec, fn in h.extra_tools():
                tools[spec["function"]["name"]] = (spec, fn)
        return list(tools.values())

    def secret(self, key):
        for h in reversed(self.hosts):
            value = h.secret(key)
            if value:
                return value
        return None

    def prompt_intro(self):
        return "\n\n".join(t.strip() for t in (h.prompt_intro() for h in self.hosts) if t and t.strip())

    def prompt_rules(self):
        out = []
        for h in self.hosts:
            out += [r for r in h.prompt_rules() if r not in out]
        return out

    def system_prompt(self):
        for h in reversed(self.hosts):
            text = h.system_prompt()
            if text:
                return text
        return None

    def register_magics(self, shell):
        for h in self.hosts:
            h.register_magics(shell)


def discover(group=ENTRY_POINT_GROUP):
    """{entry-point name: host class} of the installed packages that have one.
    A host that cannot be imported is skipped: one broken package must not
    take %ei down."""
    from importlib import metadata

    try:
        points = metadata.entry_points(group=group)
    except TypeError:  # Python < 3.10
        points = metadata.entry_points().get(group, [])
    found = {}
    for point in points:
        try:
            found[point.name] = point.load()
        except Exception:
            continue
    return found


def ordered(found):
    """The names of `found` with what each `requires` before it (a name that
    is not installed is left out; a cycle is cut where it is found)."""
    out, state = [], {}

    def visit(name):
        if state.get(name):
            return
        state[name] = True
        for need in getattr(found[name], "requires", ()) or ():
            if need in found:
                visit(need)
        out.append(name)

    for name in sorted(found):
        visit(name)
    return out


def combine(found):
    """One Host from {name: class or instance}."""
    hosts = []
    for name in ordered(found):
        obj = found[name]
        try:
            hosts.append(adapt(obj() if isinstance(obj, type) else obj))
        except Exception:
            continue
    if not hosts:
        return Host()
    return hosts[0] if len(hosts) == 1 else CompositeHost(hosts)


#: hosts looked for by module when their package is used from a checkout
#: (PYTHONPATH), where no entry point is installed
KNOWN_HOSTS = {"escape": "escape.ei_host:EscapeHost"}


def _import_host(spec):
    import importlib

    module, _, attr = spec.partition(":")
    try:
        return getattr(importlib.import_module(module), attr)
    except Exception:
        return None


_default = {"host": None}


def default_host(refresh=False):
    """The host of this process: every installed one, merged. Inside eco,
    eco's own host is always there (also when the package was not installed
    again after it got its entry point)."""
    if _default["host"] is None or refresh:
        found = discover()
        if "eco" not in found:
            from eco.ei_eco import EcoHost

            found["eco"] = EcoHost
        for name, module in KNOWN_HOSTS.items():  # a checkout on PYTHONPATH has no entry point
            if name not in found:
                cls = _import_host(module)
                if cls is not None:
                    found[name] = cls
        _default["host"] = combine(found)
    return _default["host"]


def parse_front_matter(text):
    """(dict, rest). Only the simple `key: value` / `key: [a, b]` lines the
    packs use -- no YAML dependency."""
    meta = {}
    if not text.startswith("---"):
        return meta, text
    end = text.find("\n---", 3)
    if end < 0:
        return meta, text
    for line in text[3:end].strip().splitlines():
        key, _, value = line.partition(":")
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            value = [v.strip() for v in value[1:-1].split(",") if v.strip()]
        meta[key.strip()] = value
    return meta, text[end + 4 :].lstrip("\n")
