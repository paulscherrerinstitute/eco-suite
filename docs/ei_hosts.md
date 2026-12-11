# Teaching `%ei`: how docs and code say what is preferred

`%ei` answers from everything it can find: these docs, eco's code, escape's
code and notebooks, every command typed in an eco console, the logbooks.
That is its strength, and also its weak spot. Ten logbook posts that do a
thing the old way outweigh one doc page that shows the new way, unless the
assistant knows which source to trust. This page is for the people who write
eco, escape or another package: how you tell `%ei` which way is the right
one, and how a package describes itself to the assistant.

You have four levers, from strongest to lightest:

| Lever | Where | What it does |
|---|---|---|
| **A guide** (knowledge pack) | `eco/ei_packs/*.md`, `escape/ei_packs/*.md` | Goes into the model's instructions when a question contains one of its words, stated as current and authoritative. |
| **`ei: preferred`** | a doc's front matter, a doc section, a docstring | Ranked first in the search; the model is told it is the maintainers' way. |
| **`ei: legacy -- use X`** | the same places, or `.. deprecated::` | Ranked last; the model does not propose it, and names X when someone asks about the old way. |
| **`ei: skip`** | the same places | Not indexed at all: drafts, internal notes, anything the assistant should not quote. |

Without any of these, the defaults already lean the right way: docs come
before commands and logbook posts, and a doc wins a tie.

## The order of trust

The model is told to weigh its sources in this order, from the most
binding to the least:

<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 250" width="640" role="img"
     aria-label="The order of trust, from guides at the top to commands and logbooks at the bottom"
     style="max-width:100%; font-family:sans-serif; font-size:14px">
  <g fill="none" stroke="currentColor" stroke-width="1.5">
    <rect x="10"  y="10"  width="300" height="32" rx="6"/>
    <rect x="30"  y="50"  width="300" height="32" rx="6"/>
    <rect x="50"  y="90"  width="300" height="32" rx="6"/>
    <rect x="70"  y="130" width="300" height="32" rx="6"/>
    <rect x="90"  y="170" width="300" height="32" rx="6"/>
    <rect x="110" y="210" width="300" height="32" rx="6" stroke-dasharray="5 4"/>
    <path d="M 450 20 L 450 232" marker-end="url(#ei-arrow)"/>
  </g>
  <defs>
    <marker id="ei-arrow" viewBox="0 0 10 10" refX="5" refY="5" markerWidth="7" markerHeight="7" orient="auto">
      <path d="M 0 0 L 10 5 L 0 10 z" fill="currentColor"/>
    </marker>
  </defs>
  <g fill="currentColor">
    <text x="22"  y="31">guides (ei_packs) in the instructions</text>
    <text x="42"  y="71">docs marked "preferred"</text>
    <text x="62"  y="111">other docs</text>
    <text x="82"  y="151">API: signatures, docstrings</text>
    <text x="102" y="191">example notebooks</text>
    <text x="122" y="231">commands, logbooks, notes</text>
    <text x="462" y="40">binding:</text>
    <text x="462" y="58">"do it this way"</text>
    <text x="462" y="210">case detail:</text>
    <text x="462" y="228">values, names, pitfalls</text>
  </g>
</svg>

Where two sources show different ways to do the same thing, the model
follows the higher one. The lower ones still matter: a logbook post knows
which ROI the last experiment used and that the motor sticks below 2 mm,
and a doc doesn't. They supply detail; they don't choose the method.
Anything marked legacy sits outside the ladder: it is shown only so the
model can say "that is the old way, use X".

## Lever 1: a guide

A guide is a short Markdown file written *for the model*: the calls that
exist today and the mistakes answers tend to make. It is the strongest
lever, because it goes into the instructions instead of competing in the
search.

```markdown
---
title: Scans and queues
words: [scan, scans, ascan, mesh, counter, exposure, queue]
---
- A scan is a call on `scans`; there is no scan class to write. The
  argument after the positions, `exposure_def`, is the exposure of the
  *first* counter in its own unit.
- `counters=[...]` replaces the default counters, so list `daq` too if
  the DAQ should record.
```

- **`words`** decide which questions get it: a question (or its follow-up)
  containing one of them. Pick the words a user would type, including the
  plural and the common misspelling.
- **Keep it to bullets**, each a fact or a rule with its exact call. Ten
  bullets are plenty; the model reads all of it for every matching
  question, and so does whoever maintains it.
- **Every name in it must exist.** eco's test suite checks the code in
  `eco/ei_packs` against eco, escape's checks every `escape.…` name in
  `escape/ei_packs`. A guide that goes out of date fails a test instead of
  misleading answers.
- **Trying a change:** a file of the same name in `~/.eco/ei_packs/`
  replaces the packaged one for your account only, and a new file there
  adds a guide. Nothing to rebuild.

Write a guide when answers keep getting one thing wrong. `%ei --gaps` shows
where that happens, and the "guide" entries there are candidates (see
{doc}`ask_eco`, "the gap log").

## Lever 2: markers in docs

A doc page or one of its sections can say how binding it is. The marker is
one line starting with `ei:`.

**A whole page**, in the front matter:

```markdown
---
ei: legacy -- see scanning.md
---
# The old scan queue
```

**One section**, as an HTML comment right under its heading. It is
invisible on the rendered page. (The examples on this page retire
`scans.meshscan` in favour of `scans.scan` for illustration only.)

```markdown
## Mesh scans
<!-- ei: preferred -->
`scans.scan((m1, 0, 1, 10), (m2, -1, 1, 20), exposure_def=100)` ...

## Mesh scans with meshscan
<!-- ei: legacy -- use scans.scan -->
...
```

A section's own marker wins over the page's. The three marks:

- **`preferred`**: ranked above everything else that matches as well,
  and shown to the model as "preferred: the maintainers' way to do this".
  Use it for the one section that shows *the* way, where several pages
  touch the same task. Marking half the docs preferred makes it mean nothing.
- **`legacy -- <what to use instead>`**: ranked below everything else
  that matches, and shown as "legacy: do not propose; use scans.scan".
  The text after `--` is what the model offers instead, so make it a call
  or a page name. Keep the old section if people still have the old code.
  The model can then answer "what does my old script do" and still steer to
  the new way.
- **`skip`**: the section or page never enters the index. Use it for drafts,
  maintainers' notes, and anything that should not be quoted to users.
  A skipped page is still on the docs website, so `skip` is not a way to
  hide information from people (see "What `skip` is not" below).

## Lever 3: markers in docstrings

The same line works in a docstring, where the assistant reads the API.
Suppose (this is an illustration, nothing is decided) eco wanted
`scans.scan` to replace the two-axis `scans.meshscan`:

```python
def scan(self, *adj_specs, scanning_order="last_fastest", ...):
    """Any scan shape: meshes, co-moving axes, ...

    ei: preferred
    """

def meshscan(self, adj1, start1, end1, n1, adj2, start2, end2, n2, exposure_def):
    """Two-axis mesh scan.

    ei: legacy -- use scans.scan((adj1, start1, end1, n1), (adj2, start2, end2, n2))
    """
```

- A **class's** marker holds for its methods, unless a method has its own.
- **`.. deprecated::`** (the Sphinx directive) counts as legacy, with its text
  as the replacement. A docstring that already says it is deprecated needs
  nothing more.
- The line stays visible in `help()`. That is intended: a person reading
  `ei: legacy -- use X` learns the same thing the model does.
- `ei: skip` keeps a public function out of the assistant's view, for
  example one meant only for maintainers.

A real example is escape's `Stream.categorizeBy`, which says
`ei: legacy -- use key_stream.digitize(bins).categorize(stream)`.

## What the model sees

Markers end up as a few words in front of each context item. With the
illustration above:

```text
[doc scanning.md > Mesh scans] (documentation, preferred: the maintainers' way to do this)
`scans.scan((m1, 0, 1, 10), (m2, -1, 1, 20), exposure_def=100)` ...

[doc scanning.md > Mesh scans with meshscan] (documentation, legacy: do not propose; use scans.scan)
...

[api eco.acquisition.scan.Scans.meshscan] (legacy: do not propose; use scans.scan(...)) meshscan(adj1, ...): Two-axis mesh scan.

[2026-11-30 14:02 console:bernina] (ok) >>> scans.meshscan(xrd.eta, ...)
```

The system prompt states the order of trust above and that legacy items are
not proposed. The command at the bottom still shows that someone ran the
old call successfully, which is useful detail, but the answer will use
`scans.scan`.

After changing a marker, the next index update reads the file again (it
happens in the background every five minutes, or at the next question).
The numbered sources under each answer show which items it used, and
`%ei --open N` shows one of them in its context.

## Hosts: how a package describes itself

eco does not hard-code what it knows about escape, and escape does not need
eco to be answerable. Each package ships a small **host** class that says
where its docs, code, examples and guides are, and what to tell the model
about it. `%ei` finds the hosts of every installed package and joins them.

escape's host, almost complete (`escape/ei_host.py`):

```python
class EscapeHost:
    name = "escape"
    requires = ()

    def pack_dirs(self):
        return (PACKAGE_DIR / "ei_packs",)

    def sources(self):
        return {"src_dirs": [PACKAGE_DIR],
                "doc_dirs": [(REPO_DIR / "docs", "escape: ")],
                "example_dirs": [(PACKAGE_DIR, "escape: ")]}

    def prompt_intro(self):
        return "escape (package escape-fel, `import escape`) is the event-based data-analysis ..."
```

and one entry in its `pyproject.toml`:

```toml
[project.entry-points."expi.hosts"]
escape = "escape.ei_host:EscapeHost"
```

That is all a package needs. It imports nothing from eco: a host is a plain
class, and every method it leaves out gets a neutral default. The methods
a host can have:

| Method | Returns |
|---|---|
| `pack_dirs()` | directories of guides |
| `sources()` | `{"src_dirs", "doc_dirs", "example_dirs"}`; a dir or a `(dir, label)` pair, the label prefixing citations (`[doc escape: stream.md > ...]`) |
| `prompt_intro()` | one paragraph for the system prompt: what the package is, its main objects |
| `prompt_rules()` | rules only this package needs (eco's: how to read `[elog]` and `[storage]` items) |
| `devices(namespace)` | the session's devices (eco: the Namespace) |
| `static_devices()` | the devices from the instrument definition, to check code outside a session |
| `extra_tools()` | lookups only this system has, `[(spec, function)]` (eco: `storage`) |
| `storage_context(question)` | rows the host can answer from directly |
| `secret(key)` | the model's API key from the host's secret store (eco: gopass) |
| `register_magics(shell)` | IPython magics (eco: `%storage`) |
| `system_prompt()` | a complete replacement for the composed prompt; rarely the right choice |

**How hosts are joined.** `requires` says which hosts a host builds on.
eco's host has `requires = ("escape",)`, so the order is escape, then eco:

- docs, sources, guides, devices and rules **add up**, general first;
- where two hosts have the same thing (a guide of the same file name, a
  tool of the same name, a secret), **the more specific one wins**, so an
  eco guide `analysis.md` would replace escape's;
- the system prompt is `You are the help assistant of escape and eco`,
  then escape's intro, then eco's, then the common rules, then each host's
  own rules.

A host that fails to import is skipped with no message: one broken package
must not take `%ei` down. Used from a git checkout on `PYTHONPATH`, escape
has no installed entry point, so eco also looks for `escape.ei_host`
directly.

**Writing a host for another package** (a detector library, a facility
toolbox): copy escape's class, point `sources()` at your docs and code,
write two or three guides for what users get wrong most often, and add the
entry point. `%ei` in an eco session then knows your package as well as it
knows escape. The entry-point group is called `expi.hosts` because the
assistant's core will become its own package, `expi-core` ("experiment
intelligence"), with eco and escape as two of its hosts.

## What `skip` is not

`ei: skip` keeps text out of the assistant's index. It does not keep it off
the docs website, out of the git repository or away from anyone who can read
the files. eco's docs are published. Hostnames, account names, internal
paths and personal details that should not be public must be removed from
the docs, not just skipped.

## Cheat sheet

| I want … | Do this |
|---|---|
| answers to stop getting X wrong | a bullet in the matching guide (`eco/ei_packs/`, `escape/ei_packs/`), with the exact call |
| one doc section to win over the others | `<!-- ei: preferred -->` under its heading |
| an old way to stop being suggested | `ei: legacy -- use <new call>` in its docstring or doc section |
| a draft or a note kept out of answers | `ei: skip` in its front matter or section |
| to try a guide change without a commit | the same file name in `~/.eco/ei_packs/` |
| my own package known to `%ei` | a host class + `[project.entry-points."expi.hosts"]` |
| to see which sources an answer used | the numbered sources under the answer; `%ei --open N` |
| to find where answers fall short | `%ei --gaps` |
