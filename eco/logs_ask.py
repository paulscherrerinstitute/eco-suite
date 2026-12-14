"""eco.logs_ask -- "how did we do X?" and "did that work?" over everything
recorded about past beamtimes. A prototype.

Sources, all in one SQLite FTS5 full-text index (standard library only):

  kernel logs   every command typed in an eco console, with what came back
                and an outcome: "ok", "warning" or "error" (see below)
  docs/*.md     eco's own documentation, split by heading
  api           eco's classes and functions: signature and first
                docstring paragraph, read from the source with `ast`
                (nothing is imported); other packages too (src_dirs),
                e.g. escape
  examples      code cells of Jupyter notebooks (example_dirs), each with
                the markdown heading above it: how a library is really used
  scilog        paragraph posts of a pgroup's logbook (index_scilog)
  documents     personal logs as .txt/.md/.pdf, scanned or photographed
                notes via a pluggable OCR (index_documents); every chunk is
                dated by the date written above it, and command-looking
                lines in it are indexed as commands of that date

Warnings: a command's outcome is "warning" when a `warning` record, or
output matching WARNING_PATTERNS (timeouts, "not connected", deprecation,
out of limits, ...), follows it before the next command. command_outcomes()
aggregates that per command shape (numbers masked), i.e. "which commands
tend to give bad results, and what did they say".

stage 2 (optional): ask() hands the top hits to a language model as context
and asks it to answer from them, citing them. Any object with a
.complete(prompt) -> str method is a backend; LlamaCppBackend (local GGUF
model, `pip install llama-cpp-python`, offline) and OpenAICompatibleBackend
(any OpenAI-style chat server) are provided, importing nothing until used.

Safety, by construction: this module only reads and returns text. Nothing
it returns is executed. No network except scilog (only when index_scilog is
called) and an explicitly configured OpenAICompatibleBackend.

    import eco.logs_ask as ask
    ask.build_index()                         # kernel logs + docs, incremental
    ask.index_scilog(pgroup="p21234")         # optional
    ask.index_documents("~/notes")            # optional; ocr=... for images
    ask.ask("how do I do a mesh scan?")
    ask.command_outcomes("att.set_transmission")
"""
import ast
import json
import os
import re
import shutil
import time
import sqlite3
import warnings
from dataclasses import dataclass
from pathlib import Path

from eco import logs_sources
from eco.widgets import kernel_registry

#: filesystems SQLite cannot rely on (locks, a journal next to the file, a
#: second open of the same file): network shares mounted by the desktop
#: (gvfs, a fuse mount) or over SMB
UNSAFE_FS = ("fuse", "cifs", "smb3", "smbfs", "9p")
INDEX_NAME = "history_index.sqlite"


def _fs_type(path):
    """The filesystem type `path` (resolved) lives on, from /proc/mounts."""
    real = os.path.realpath(path)
    best, kind = "", ""
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mount = parts[1].replace("\\040", " ")
                if (real == mount or real.startswith(mount.rstrip("/") + "/")) and len(mount) > len(best):
                    best, kind = mount, parts[2]
    except OSError:
        return ""
    return kind


def index_dir():
    """Where the index lives: ~/.eco, unless that is on a filesystem SQLite
    cannot rely on (on gac-bernina it is a gvfs network share: "unable to
    open database file"); then ~/.cache/eco, or else a per-user directory
    in /tmp. $ECO_INDEX_DIR overrides."""
    import getpass
    import tempfile

    env = os.environ.get("ECO_INDEX_DIR")
    if env:
        return Path(env).expanduser()
    home = Path.home()
    for d in (home / ".eco", home / ".cache" / "eco", Path(tempfile.gettempdir()) / f"eco-index-{getpass.getuser()}"):
        probe = d
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent  # the nearest existing directory decides
        if not _fs_type(probe).startswith(UNSAFE_FS):
            return d
    return home / ".eco"


DEFAULT_DB = index_dir() / INDEX_NAME
#: where the index was before it moved off an unsafe filesystem
LEGACY_DB = Path.home() / ".eco" / INDEX_NAME
DOCS_DIR = Path(__file__).resolve().parents[1] / "docs"
SRC_DIR = Path(__file__).resolve().parent
_SRC_SKIP = ("textual test", "__pycache__")
_MAX_OUTCOME = 400  # chars of result/error/output kept per command
_SCHEMA_VERSION = 2
_API_VERSION = "4"  # bump when _api_chunks/_doc_chunks change: re-extracts the api and doc items only

#: output (results, printed text, logged warnings) matching one of these
#: marks the command it followed as "warning". Case-insensitive. Extend it
#: from the most frequent warning/stderr lines in real kernel logs.
WARNING_PATTERNS = [
    r"\bwarn(ing)?s?\b",
    r"deprecat",
    r"time[ d]?out",
    r"not connected|disconnected|no connection",
    r"\bfail(ed|ure|s)?\b",
    r"could not|cannot|can't|unable to",
    r"out of (range|limits?)|limit (switch|reached|violation)|soft ?limit",
    r"\binvalid\b",
    r"\bnan\b",
]
_WARN_RX = re.compile("|".join(f"(?:{p})" for p in WARNING_PATTERNS), re.I)

_STATUS_ORDER = {"ok": 0, "warning": 1, "error": 2}


@dataclass
class Hit:
    kind: str  # "command" | "doc" | "api" | "example" | "scilog" | "elog" | "note" | "note_command" | "howto" | "magic"
    text: str  # the command, or the text chunk
    context: str  # command: what came back; doc: "file > heading"; scilog/note: author/file
    status: str  # "ok" | "warning" | "error" (commands); "ok" otherwise
    flags: str  # command: the warning/error text that set its status
    t: float  # when (0 if unknown)
    source: str  # session label, doc path, "scilog <pgroup>", note file
    score: float
    path: str = ""  # the file it came from, scilog:<logbook id>:<post id> or elog:<logbook>:<entry id>
    #: howto: when the section was first written (t: when it last changed)
    t0: float = 0.0

    @property
    def ok(self):
        return self.status == "ok"

    def cite(self):
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(self.t)) if self.t else "undated"
        if self.kind == "command":
            return f"[{when} {self.source}]"
        if self.kind == "doc":
            return f"[doc {self.context}]"
        if self.kind == "api":
            return f"[api {self.context}]"
        if self.kind == "example":
            return f"[example {self.context}]"
        if self.kind == "scilog":
            return f"[scilog {when} {self.context}]"
        if self.kind == "elog":
            return f"[elog {when} {self.context}]"
        if self.kind == "howto":
            return f"[howto {self.context}, {_dates(self)}]"
        if self.kind == "magic":
            return f"[magic {self.context}]"
        return f"[note {when} {Path(self.source).name}]"

    def location(self):
        """Where to look it up: the elog entry's or SciLog logbook's address, or file:line
        (the line of the command, heading or definition when it is found)."""
        return item_location(self)


def _connect(db_path):
    db_path = Path(db_path)
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)  # history and logbook posts: private
    if db_path == DEFAULT_DB != LEGACY_DB and not db_path.exists() and LEGACY_DB.exists():
        try:  # moved off the network share: keep what was indexed there
            shutil.copyfile(LEGACY_DB, db_path)
        except OSError:
            pass
    # the elog may be written by a thread of its own (eco.ei: its first read)
    # while a question searches or updates the rest: wait for it, do not fail
    con = sqlite3.connect(str(db_path), timeout=60)
    if con.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA_VERSION:
        # prototype: an index is a cache of files that are still on disk,
        # so an old layout is simply rebuilt
        con.executescript("DROP TABLE IF EXISTS items; DROP TABLE IF EXISTS files; DROP TABLE IF EXISTS meta;")
        con.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
    con.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, mtime REAL, size INTEGER)")
    con.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    con.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS items USING fts5("
        "text, context, kind UNINDEXED, status UNINDEXED, flags UNINDEXED, t UNINDEXED,"
        " source UNINDEXED, path UNINDEXED)"
    )
    return con


# -- kernel logs ----------------------------------------------------------------


def classify_output(event, rec):
    """(status, flag_text) for one record that followed a command."""
    if event == "error":
        return "error", f"{rec.get('ename', '')}: {rec.get('evalue', '')}"
    if event == "warning":
        return "warning", f"{rec.get('category', 'Warning')}: {rec.get('text', '')}"
    text = str(rec.get("text", "") or "")
    m = _WARN_RX.search(text)
    if m:
        line = next((ln for ln in text.splitlines() if _WARN_RX.search(ln)), text)
        return "warning", line.strip()[:200]
    return "ok", ""


#: commands not indexed: the assistant's own questions (their printed
#: answers would otherwise come back as "what that command returned")
_SKIP_COMMANDS = re.compile(r"^(%%?ei\b|get_ipython\(\)\.run_(line|cell)_magic\(['\"]ei['\"])")


def _command_episodes(path):
    """(code, outcome, status, flags, t, session_label) per input/
    widget_control record of one kernel log: outcome and status come from
    everything up to the next input."""
    session = path.stem
    episodes, cur = [], None
    for line in path.read_text(errors="replace").splitlines():
        try:
            rec = json.loads(line)
            event, t = rec.get("event"), float(rec.get("t"))
        except Exception:
            continue
        if event in ("session_start", "session_start_subprocess"):
            session = f"{rec.get('kind', '')}:{rec.get('label', '')}"
        elif event in ("input", "widget_control"):
            if cur:
                episodes.append(cur)
            code = str(rec.get("code", "")).strip()
            cur = [code, "", "ok", "", t, session] if code and not _SKIP_COMMANDS.match(code) else None
        elif cur is not None and event not in ("session_end",):
            status, flag = classify_output(event, rec)
            if _STATUS_ORDER[status] > _STATUS_ORDER[cur[2]]:
                cur[2], cur[3] = status, flag
            piece = flag if event in ("error", "warning") else str(rec.get("text", "") or "")
            if len(cur[1]) < _MAX_OUTCOME:
                cur[1] = (cur[1] + "\n" + piece).strip()[:_MAX_OUTCOME]
    if cur:
        episodes.append(cur)
    return episodes


# -- what the authors say about their own docs and code: "ei:" markers ----------
#
# One line, in a doc's front matter (`ei: preferred`), in a doc section
# (`<!-- ei: legacy -- use scans.scan -->`, invisible on the rendered page),
# or in a docstring (`ei: preferred`). Three marks:
#   preferred  ranked first; the model is told this is the way to do it
#   legacy     ranked last; the model does not propose it, and names the
#              replacement given after "--"
#   skip       not indexed at all (drafts, internal notes)
# A docstring's `.. deprecated::` counts as legacy. See docs/ei_hosts.md.

MARKS = ("preferred", "legacy", "skip")
_MARK_RX = re.compile(
    r"^[ \t]*(?:<!--[ \t]*)?ei:[ \t]*(preferred|legacy|skip)\b[ \t]*(?:--[ \t]*(.*?))?[ \t]*(?:-->)?[ \t]*$",
    re.I | re.M,
)
_DEPRECATED_RX = re.compile(r"^[ \t]*\.\. deprecated::[^\n]*\n?((?:[ \t]+\S[^\n]*\n?)*)", re.M)
#: search-rank bonus of a mark (in "query words covered"; a doc gets 0.5 besides)
MARK_BONUS = {"preferred": 1.0, "legacy": -1.0}


def find_mark(text):
    """(mark, note, text without the marker line): the first ei: marker of
    `text` ("" when there is none; a `.. deprecated::` directive is legacy)."""
    text = text or ""
    m = _MARK_RX.search(text)
    if m:
        return m.group(1).lower(), (m.group(2) or "").strip(), (text[: m.start()] + text[m.end() :]).strip("\n")
    d = _DEPRECATED_RX.search(text)
    if d:
        return "legacy", " ".join(d.group(1).split()), text
    return "", "", text


def mark_flag(mark, note=""):
    """The flags column of a marked item: "preferred", "legacy", "legacy: use X"."""
    if mark == "legacy" and note:
        return f"legacy: {note}"
    return mark if mark in ("preferred", "legacy") else ""


def item_mark(hit):
    """(mark, note) of an indexed doc/api/example item."""
    if hit.kind not in ("doc", "api", "example") or not hit.flags:
        return "", ""
    mark, _, note = hit.flags.partition(":")
    return (mark, note.strip()) if mark in ("preferred", "legacy") else ("", "")


def _front_matter(text):
    """(dict of the simple `key: value` lines, rest) of a markdown text."""
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    meta = {}
    for line in text[4:end].splitlines():
        key, sep, value = line.partition(":")
        if sep:
            meta[key.strip().lower()] = value.strip()
    return meta, text[end + 5 :]


def _doc_chunks_marked(path, label=""):
    """(heading path, chunk text, flags) per markdown section; `label`
    prefixes the heading path ("escape: quickstart.md > Loading a run").
    A front-matter `ei:` marks every section, a marker line in a section
    marks that one (and wins); "skip" leaves sections out."""
    meta, text = _front_matter(path.read_text(errors="replace"))
    file_mark, file_note, _ = find_mark("ei: " + meta["ei"]) if meta.get("ei") else ("", "", "")
    if file_mark == "skip":
        return []
    chunks, title, heading, buf = [], path.stem, "", []

    def flush():
        body = "\n".join(buf).strip()
        mark, note, body = find_mark(body)
        body = body.strip()
        if not body or mark == "skip":
            return
        if not mark:
            mark, note = file_mark, file_note
        chunks.append((f"{label}{path.name} > {heading or title}", body, mark_flag(mark, note)))

    for line in text.splitlines():
        m = re.match(r"^(#{1,3})\s+(.*)", line)
        if m:
            flush()
            buf = []
            if len(m.group(1)) == 1:
                title = m.group(2)
            heading = m.group(2)
        else:
            buf.append(line)
    flush()
    return chunks


def _doc_chunks(path, label=""):
    """(heading path, chunk text) per markdown section (see _doc_chunks_marked)."""
    return [(where, text) for where, text, _flags in _doc_chunks_marked(path, label)]


def _first_paragraph(doc, limit=600):
    doc = (doc or "").strip()
    return doc.split("\n\n")[0].strip()[:limit]


def _signature(node):
    """`(a, b=1, *args, c=None, **kw)` of a def, defaults abbreviated."""
    try:
        sig = ast.unparse(node.args)
    except Exception:
        return "(...)"
    return f"({sig[:200]})"


def _docstring_mark(node, inherited=("", "")):
    """(mark, note, docstring without the marker) of a def/class node."""
    mark, note, doc = find_mark(ast.get_docstring(node) or "")
    if not mark:
        mark, note = inherited
    return mark, note, doc


def _api_chunks_marked(path, src_root=SRC_DIR):
    """(qualified name, text, flags) per public class and function of one
    source file of the package in `src_root` (named after that directory):
    signature plus first docstring paragraph; a class also lists its
    public methods and the components it _append()s, so "what can `att`
    do" and "the fel energy" find them. An `ei:` line (or `.. deprecated::`)
    in a docstring marks the item; a class's mark holds for its methods
    unless they have their own; "skip" leaves the item out. An `ei:` line in
    the module's docstring holds for everything in it ("skip": internal code,
    e.g. a front-end's server side, that users never call)."""
    try:
        module = ".".join((Path(src_root).name, *path.relative_to(src_root).with_suffix("").parts))
    except ValueError:
        module = path.stem
    module = module.removesuffix(".__init__")
    with warnings.catch_warnings():  # old files' invalid escape sequences
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(path.read_text(errors="replace"))
    module_mark, module_note, _ = find_mark(ast.get_docstring(tree))
    if module_mark == "skip":
        return []
    inherited = (module_mark, module_note) if module_mark in ("preferred", "legacy") else ("", "")
    chunks = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            cmark, cnote, cdoc = _docstring_mark(node, inherited)
            if cmark == "skip":
                continue
            bases = ", ".join(ast.unparse(b) for b in node.bases)[:120]
            methods, init_sig = [], ""
            for item in node.body:
                if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if item.name == "__init__":
                    init_sig = _signature(item).replace("(self, ", "(").replace("(self)", "()")
                elif not item.name.startswith("_") or item.name.startswith("_widget_"):
                    mmark, mnote, mdoc = _docstring_mark(item, (cmark, cnote))
                    if mmark == "skip":
                        continue
                    methods.append(item.name)
                    doc = _first_paragraph(mdoc)
                    if doc:
                        sig = _signature(item).replace("(self, ", "(").replace("(self)", "()")
                        chunks.append((f"{module}.{node.name}.{item.name}", f"{node.name}.{item.name}{sig}: {doc}",
                                       mark_flag(mmark, mnote)))
            text = f"class {node.name}({bases}){init_sig and ' ' + node.name + init_sig}: {_first_paragraph(cdoc)}"
            if methods:
                text += "\nmethods: " + ", ".join(methods)[:800]
            components = _appended_components(node)
            if components:
                text += "\ncomponents: " + ", ".join(components)[:1500]
            chunks.append((f"{module}.{node.name}", text, mark_flag(cmark, cnote)))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            mark, note, doc = _docstring_mark(node, inherited)
            doc = _first_paragraph(doc)
            if doc and mark != "skip":
                chunks.append((f"{module}.{node.name}", f"{node.name}{_signature(node)}: {doc}", mark_flag(mark, note)))
    return chunks


def _api_chunks(path, src_root=SRC_DIR):
    """(qualified name, text) per public class and function (see _api_chunks_marked)."""
    return [(name, text) for name, text, _flags in _api_chunks_marked(path, src_root)]


def _appended_components(class_node):
    """["name (Class)", ...] for every self._append(Class, ..., name="name")
    in a class body -- an Assembly's children, which no signature shows."""
    out = []
    for call in ast.walk(class_node):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "_append"):
            continue
        name = next(
            (kw.value.value for kw in call.keywords if kw.arg == "name" and isinstance(kw.value, ast.Constant)),
            None,
        )
        if not isinstance(name, str):
            continue
        factory = ast.unparse(call.args[0])[:40] if call.args else ""
        entry = f"{name} ({factory})" if factory else name
        if entry not in out:
            out.append(entry)
    return out


_MAX_CELL = 1500  # chars of one notebook code cell


def _notebook_chunks(path):
    """(where, code) per non-empty code cell of a notebook; `where` is
    "<notebook> > <nearest markdown heading or line above>"."""
    nb = json.loads(path.read_text(errors="replace"))
    cells = nb.get("cells") or [c for ws in nb.get("worksheets", []) for c in ws.get("cells", [])]
    chunks, heading = [], ""
    for cell in cells:
        src = cell.get("source", "")
        src = "".join(src) if isinstance(src, list) else str(src)
        if cell.get("cell_type") == "markdown":
            lines = [ln.strip() for ln in src.splitlines() if ln.strip()]
            heads = [ln.lstrip("#").strip() for ln in lines if ln.startswith("#")]
            if heads or lines:
                heading = (heads[-1] if heads else lines[0])[:120]
        elif cell.get("cell_type") == "code" and src.strip():
            chunks.append((f"{path.name} > {heading}" if heading else path.name, src.strip()[:_MAX_CELL]))
    return chunks


def _index_files(con, sources, rows_for):
    """Shared incremental loop: (re)index each (path, what) whose mtime/size
    changed; rows_for(path, what) -> rows. Returns (n_indexed, notes)."""
    known = {p: (m, s) for p, m, s in con.execute("SELECT path, mtime, size FROM files")}
    n, notes = 0, {}
    with con:
        for path, what in sources:
            try:
                st = path.stat()
            except OSError:
                continue
            if known.get(str(path)) == (st.st_mtime, st.st_size):
                continue
            try:
                rows, note = rows_for(path, what)
            except Exception as exc:
                notes[str(path)] = f"{type(exc).__name__}: {exc}"
                continue  # no files row written: retried next time
            if note:
                notes[str(path)] = note
            con.execute("DELETE FROM items WHERE path = ?", (str(path),))
            con.executemany("INSERT INTO items VALUES (?,?,?,?,?,?,?,?)", rows)
            con.execute("INSERT OR REPLACE INTO files VALUES (?,?,?)", (str(path), st.st_mtime, st.st_size))
            n += 1
    return n, notes


def _dir_and_label(entry):
    return (Path(entry[0]), entry[1]) if isinstance(entry, (tuple, list)) else (Path(entry), "")


def _invalidate_old_api_items(con):
    """Forget the api and doc items of an older _api_chunks/_doc_chunks, so
    their files are read again -- without dropping SciLog posts and
    transcribed notes, which cost a download or a model call to get back."""
    row = con.execute("SELECT value FROM meta WHERE key = 'api_version'").fetchone()
    if row and row[0] == _API_VERSION:
        return
    with con:
        paths = [p for (p,) in con.execute("SELECT DISTINCT path FROM items WHERE kind IN ('api', 'doc')")]
        con.execute("DELETE FROM items WHERE kind IN ('api', 'doc')")
        con.executemany("DELETE FROM files WHERE path = ?", [(p,) for p in paths])
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('api_version', ?)", (_API_VERSION,))


def _forget_unlisted(con, sources):
    """Drop docs, api and examples whose file is no longer among the sources:
    deleted, or from another checkout an earlier session ran from. Otherwise
    an outdated copy of a doc keeps answering next to the current one."""
    listed = {str(p) for p, what in sources if what != "log"}
    with con:
        stale = [p for (p,) in con.execute(
            "SELECT DISTINCT path FROM items WHERE kind IN ('doc', 'api', 'example')") if p not in listed]
        con.executemany("DELETE FROM items WHERE path = ? AND kind IN ('doc', 'api', 'example')",
                        [(p,) for p in stale])
        con.executemany("DELETE FROM files WHERE path = ?", [(p,) for p in stale])


def build_index(db_path=DEFAULT_DB, log_dir=None, doc_dirs=(DOCS_DIR,), src_dirs=(SRC_DIR,), example_dirs=()):
    """Add new/changed kernel logs, docs, package sources (api) and
    notebooks (examples) to the index; unchanged files (same mtime and
    size) are skipped, so re-running is cheap.

    doc_dirs / example_dirs: directories, or (directory, label) pairs --
    the label prefixes where an item comes from ("escape: "). src_dirs:
    package directories; their name is the module prefix ("escape").
    Returns {"files_indexed": n, "items": total}."""
    con = _connect(db_path)
    _invalidate_old_api_items(con)
    sources = [(p, "log") for p in kernel_registry.find_all_logs(log_dir)]
    for entry in doc_dirs:
        if not entry:
            continue
        d, label = _dir_and_label(entry)
        if d.exists():
            sources += [(p, ("doc", label)) for p in sorted(d.rglob("*.md")) if "_build" not in p.parts]
    for d in src_dirs:
        if d and Path(d).exists():
            sources += [
                (p, ("api", Path(d))) for p in sorted(Path(d).rglob("*.py"))
                if not any(skip in p.parts for skip in _SRC_SKIP)
            ]
    for entry in example_dirs:
        if not entry:
            continue
        d, label = _dir_and_label(entry)
        if d.is_file():
            sources.append((d, ("example", label)))
        elif d.exists():
            sources += [
                (p, ("example", label)) for p in sorted(d.rglob("*.ipynb"))
                if ".ipynb_checkpoints" not in p.parts
            ]

    _forget_unlisted(con, sources)

    def rows_for(path, what):
        if what == "log":
            return [
                (code, out, "command", status, flags, t, sess, str(path))
                for code, out, status, flags, t, sess in _command_episodes(path)
            ], ""
        what, arg = what
        if what == "api":
            chunks = _api_chunks_marked(path, src_root=arg)
        elif what == "example":
            chunks = [(arg + where, code) for where, code in _notebook_chunks(path)]
            t = path.stat().st_mtime
            return [(code, where, "example", "ok", "", t, str(path), str(path)) for where, code in chunks], ""
        else:
            chunks = _doc_chunks_marked(path, label=arg)
        return [(text, where, what, "ok", flags, 0.0, str(path), str(path)) for where, text, flags in chunks], ""

    n, _notes = _index_files(con, sources, rows_for)
    total = con.execute("SELECT count(*) FROM items").fetchone()[0]
    con.close()
    return {"files_indexed": n, "items": total}


# -- personal logs, scans, scilog -----------------------------------------------


def index_documents(paths, db_path=DEFAULT_DB, ocr=None):
    """Index personal logs: files or directories (recursively) of
    .txt/.md/.log/.pdf, and images if `ocr` (PIL.Image -> str) is given.
    Each chunk is dated by the date written above it (logs_sources.
    dated_chunks; file mtime if none), and every command-looking line in it
    becomes a "note_command" item of that date, so it is found like a typed
    command. Incremental like build_index. Returns {"files_indexed", "items",
    "notes": {path: why skipped/partial}}."""
    if isinstance(paths, (str, Path)):
        paths = [paths]
    files = []
    for p in paths:
        p = Path(p).expanduser()
        cand = sorted(p.rglob("*")) if p.is_dir() else [p]
        files += [
            f for f in cand
            if f.is_file() and f.suffix.lower() in (logs_sources.TEXT_SUFFIXES | logs_sources.IMAGE_SUFFIXES | {".pdf"})
        ]
    con = _connect(db_path)

    def rows_for(path, _what):
        text, note = logs_sources.document_text(path, ocr=ocr)
        if not text.strip():
            raise ValueError(note or "no text")
        rows = []
        for t, chunk in logs_sources.dated_chunks(text, default_t=path.stat().st_mtime):
            rows.append((chunk, path.name, "note", "ok", "", t or 0.0, str(path), str(path)))
            for cmd in logs_sources.command_lines(chunk):
                rows.append((cmd, chunk[:300], "note_command", "ok", "", t or 0.0, str(path), str(path)))
        return rows, note

    n, notes = _index_files(con, [(f, "document") for f in files], rows_for)
    total = con.execute("SELECT count(*) FROM items").fetchone()[0]
    con.close()
    return {"files_indexed": n, "items": total, "notes": notes}


def index_scilog(pgroup=None, db_path=DEFAULT_DB, client=None, limit=500):
    """Fetch scilog paragraph posts newer than the last fetch for this
    pgroup and index them (dated by their creation time; command-looking
    lines also as "note_command"). `client` defaults to eco's configured
    scilog client (eco.logs._scilog_client). Returns {"new_posts", "items"}."""
    if client is None:
        from eco.logs import _scilog_client

        client = _scilog_client(pgroup=pgroup)
    key = f"scilog_last:{pgroup}"
    con = _connect(db_path)
    row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    posts = logs_sources.scilog_snippets(client, after_iso=row[0] if row else None, limit=limit)
    with con:
        for p in posts:
            path = f"scilog:{pgroup}:{p['id']}"
            con.execute("DELETE FROM items WHERE path = ?", (path,))
            context = p["author"] + (f" [{', '.join(p['tags'])}]" if p["tags"] else "")
            source = f"scilog {pgroup}"
            con.execute("INSERT INTO items VALUES (?,?,?,?,?,?,?,?)", (p["text"], context, "scilog", "ok", "", p["t"], source, path))
            for cmd in logs_sources.command_lines(p["text"]):
                con.execute(
                    "INSERT INTO items VALUES (?,?,?,?,?,?,?,?)",
                    (cmd, p["text"][:300], "note_command", "ok", "", p["t"], source, path),
                )
        if posts:
            con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, posts[-1]["created_at"]))
    total = con.execute("SELECT count(*) FROM items").fetchone()[0]
    con.close()
    return {"new_posts": len(posts), "items": total}


# -- querying -----------------------------------------------------------------------


#: question words that match everything and rank nothing
STOPWORDS = frozenset(
    "a an and are as at be by can could do does did for from has have how i if in into is it its me my "
    "of on or our should so that the their them then there these this to use used using was we were "
    "what when where which who why will with would you your please want need eco "
    # chatty words that match every post saying "looks like ..."
    "look looks like show see get make way something some any just".split()
)


def _query_words(text):
    # same split as FTS5's unicode61 tokenizer: "att.set_transmission(0.1)"
    # -> att, set, transmission, 0, 1
    return list(dict.fromkeys(w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 1 and w not in STOPWORDS))


def _fts_query(text):
    # a word of two letters ("pm", "ev") and a number as themselves: as
    # prefixes they match half the dictionary, or 1500 for 150
    return " OR ".join(f'"{w}"' if _exact(w) else f'"{w}"*' for w in _query_words(text))


def _exact(word):
    return len(word) < 3 or word.isdigit()


def _coverage(words, text, context):
    """How many of the query words an item contains (longer ones as
    prefix), in its first 600 characters: an automatic run post with a
    status dump of everything would contain them all."""
    tokens = set(re.findall(r"[a-z0-9]+", f"{text[:600]} {context}".lower()))
    return sum(w in tokens if _exact(w) else any(t.startswith(w) for t in tokens) for w in words)


ALL_KINDS = ("command", "doc", "api", "example", "scilog", "elog", "note", "note_command", "howto")


def search(
    query, k=10, db_path=DEFAULT_DB, kinds=ALL_KINDS, only_ok=False, since=None, until=None,
    context_prefix=None, exclude_prefix=None, howto_indexes=(),
):
    """Best-matching index items for `query` (plain words, no syntax
    needed): those containing the most of its words first, then by full-
    text rank. Optionally only between `since`/`until` (epoch seconds), and
    only items whose context starts (or, exclude_prefix: does not start)
    with a prefix -- a doc label like "escape: ", or a module like
    "escape.". Repeated identical items are collapsed to their latest
    occurrence."""
    q = _fts_query(query)
    if not q:
        return []
    kinds = tuple(kinds)
    if "howto" in kinds and howto_indexes:
        howtos = search_howtos(query, k=k, paths=howto_indexes, since=since, until=until)
        rest = tuple(x for x in kinds if x != "howto")
        if not rest:
            return howtos
        others = search(query, k=k, db_path=db_path, kinds=rest, only_ok=only_ok, since=since, until=until,
                        context_prefix=context_prefix, exclude_prefix=exclude_prefix)
        # one list: the others keep their order, howtos interleave by score
        return _interleave(others, howtos, k)
    where, params = f"items MATCH ? AND kind IN ({','.join('?' * len(kinds))})", [q, *kinds]
    if context_prefix is not None:
        # substr, not LIKE: '_' in a module name is no wildcard here
        where += " AND substr(context, 1, ?) = ?"
        params += [len(context_prefix), context_prefix]
    if exclude_prefix is not None:
        where += " AND substr(context, 1, ?) != ?"
        params += [len(exclude_prefix), exclude_prefix]
    con = _connect(db_path)
    rows = con.execute(
        "SELECT text, context, kind, status, flags, t, source, bm25(items), path FROM items"
        f" WHERE {where} ORDER BY bm25(items) LIMIT ?",
        (*params, max(k * 10, 300)),
    ).fetchall()
    con.close()
    # bm25 alone ranks a long post matching one word often above a short
    # command matching three of them
    words = _query_words(query)
    # a doc wins a tie in coverage (documentation is the convention); an
    # item its authors marked preferred / legacy moves up / down by a word
    def rank(r):
        bonus = 0.5 if r[2] == "doc" else 0.0
        if r[2] in ("doc", "api") and r[4]:
            bonus += MARK_BONUS.get(r[4].partition(":")[0], 0.0)
        return (-(_coverage(words, r[0], r[1]) + bonus), r[7])

    rows.sort(key=rank)
    hits, seen = [], set()
    for text, context, kind, status, flags, t, source, score, path in rows:
        t = float(t or 0)
        if kind not in kinds or (only_ok and status != "ok"):
            continue
        if (since is not None and t < since) or (until is not None and t > until):
            continue
        key = (kind, text)
        if key in seen:
            continue
        seen.add(key)
        hits.append(Hit(kind, text, context, status, flags, t, source, -float(score), path or ""))
        if len(hits) >= k:
            break
    return hits


def _interleave(a, b, k):
    out = []
    while (a or b) and len(out) < k:
        for lst in (a, b):
            if lst and len(out) < k:
                out.append(lst.pop(0))
    return out


# -- dated howto indexes ------------------------------------------------------------
#
# A howto index is a separate SQLite file made by some other tool (e.g. a
# harvester of a shared document folder that compares every revision): one
# row per section, with when it was first written and when it last changed.
# eco only reads it. Tables used:
#
#   sections(id, title, heading_path, link, text, written, last_changed, authors)
#   sections_fts(title, heading_path, text)    FTS5, rowid = sections.id
#   blocks(section_id, ord, text, written, last_changed)   optional: dates per
#       paragraph, shown inside a section whose paragraphs differ in age
#
# Dates are ISO 8601 strings. Older sections rank lower; the model is told
# the dates and to prefer the newer of two that disagree.

#: a section this many years old counts half as much as a new one
HOWTO_HALF_AGE_YEARS = 3.0
#: older than this (years): marked "may be outdated" for the model
HOWTO_OLD_YEARS = 3.0


def _iso_t(text):
    if not text:
        return 0.0
    try:
        from datetime import datetime

        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _day(t):
    return time.strftime("%Y-%m-%d", time.localtime(t)) if t else "undated"


def _dates(hit):
    if hit.t0 and _day(hit.t0) != _day(hit.t):
        return f"written {_day(hit.t0)}, last changed {_day(hit.t)}"
    return f"written {_day(hit.t)}"


def howto_age_years(hit, now=None):
    return max(0.0, ((now or time.time()) - hit.t) / (365.25 * 86400)) if hit.t else 99.0


def _howto_recency(t, now):
    age = max(0.0, (now - t) / (365.25 * 86400)) if t else 99.0
    return 1.0 / (1.0 + age / HOWTO_HALF_AGE_YEARS)


def _open_ro(path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.execute("SELECT 1 FROM sections_fts LIMIT 1")
    return con


def _block_dated_text(con, section_id, text):
    """The section's text with each paragraph's date in front, when its
    paragraphs were written or changed at different times; else `text`."""
    try:
        rows = con.execute(
            "SELECT text, written, last_changed FROM blocks WHERE section_id = ? ORDER BY ord", (section_id,)
        ).fetchall()
    except sqlite3.Error:
        return text
    if not rows or len({(r[2] or r[1] or "")[:10] for r in rows}) < 2:
        return text
    out = []
    for body, written, changed in rows:
        w, c = (written or "")[:10], (changed or "")[:10]
        out.append(f"[{w}{', changed ' + c if c and c != w else ''}] {body}")
    return "\n\n".join(out)


def howto_index_summary(path):
    """One line about a howto index: sections, documents, newest change."""
    path = Path(path)
    if not path.is_file():
        return f"{path}: not there (skipped)"
    try:
        con = _open_ro(path)
        n, newest = con.execute("SELECT count(*), max(last_changed) FROM sections").fetchone()
        docs = con.execute("SELECT count(DISTINCT title) FROM sections").fetchone()[0]
        con.close()
    except sqlite3.Error as exc:
        return f"{path}: not readable as a howto index ({exc})"
    return f"{path}: {n} sections from {docs} documents, newest change {(newest or '')[:10] or 'unknown'}"


def search_howtos(query, k=10, paths=(), since=None, until=None, now=None):
    """Best sections of the dated howto indexes at `paths` for `query`: most
    query words first, newer sections ahead of older ones that match as well.
    Missing or unreadable files are skipped."""
    q = _fts_query(query)
    if not q:
        return []
    now = now or time.time()
    words = _query_words(query)
    found = []
    for path in paths:
        path = Path(path).expanduser()
        if not path.is_file():
            continue
        try:
            con = _open_ro(path)
            rows = con.execute(
                "SELECT s.id, s.title, s.heading_path, s.link, s.text, s.written, s.last_changed, s.authors,"
                " bm25(sections_fts) FROM sections_fts JOIN sections s ON s.id = sections_fts.rowid"
                " WHERE sections_fts MATCH ? ORDER BY bm25(sections_fts) LIMIT ?",
                (q, max(k * 10, 100)),
            ).fetchall()
        except sqlite3.Error:
            continue
        for sid, title, heading, link, text, written, changed, authors, score in rows:
            t, t0 = _iso_t(changed), _iso_t(written)
            if (since is not None and t < since) or (until is not None and t0 > until):
                continue
            context = f"{title} > {heading}" if heading else title
            cov = _coverage(words, text, context)
            found.append((-(cov + _howto_recency(t, now)), score, con, sid, Hit(
                "howto", text, context, "ok", authors or "", t, str(path), -float(score), link or "", t0)))
    found.sort(key=lambda f: (f[0], f[1]))
    hits, seen = [], set()
    for _r, _s, con, sid, hit in found:
        key = " ".join(hit.text.split())
        if key in seen:  # the same text copied into two documents: the better-ranked one
            continue
        seen.add(key)
        hit.text = _block_dated_text(con, sid, hit.text)
        hits.append(hit)
        if len(hits) >= k:
            break
    for con in {f[2] for f in found}:
        con.close()
    return hits


def recent(since, until=None, kinds=("elog", "scilog"), limit=25, db_path=DEFAULT_DB):
    """Items written between `since` and `until` (epoch seconds), newest
    first -- for questions about a time ("what happened since yesterday?"),
    which name no words to search for."""
    kinds = tuple(kinds)
    con = _connect(db_path)
    rows = con.execute(
        "SELECT text, context, kind, status, flags, t, source, path FROM items"
        f" WHERE kind IN ({','.join('?' * len(kinds))}) AND CAST(t AS REAL) >= ?"
        + (" AND CAST(t AS REAL) <= ?" if until is not None else "")
        + " ORDER BY CAST(t AS REAL) DESC LIMIT ?",
        (*kinds, since, *([until] if until is not None else []), limit),
    ).fetchall()
    con.close()
    return [Hit(kind, text, context, status, flags, float(t), source, 0.0, path or "")
            for text, context, kind, status, flags, t, source, path in rows]


# -- where an item came from ----------------------------------------------------

SCILOG_WEB = "https://scilog.psi.ch"
ELOG_WEB = "https://elog-gfa.psi.ch"


def scilog_ids(path):
    """(logbook id, post id) of an item path "scilog:<logbook>:<post>", or
    (None, None). Posts indexed by the older per-pgroup fetch have the
    pgroup in place of the logbook id; for those the logbook is None."""
    parts = (path or "").split(":")
    if len(parts) != 3 or parts[0] != "scilog":
        return None, None
    logbook = None if re.fullmatch(r"p\d{5}|None|", parts[1]) else parts[1]
    return logbook, parts[2]


def elog_ids(path):
    """(logbook, entry id) of an item path "elog:<logbook>:<entry>", or (None, None)."""
    parts = (path or "").rsplit(":", 1)
    if len(parts) != 2 or not parts[0].startswith("elog:") or not parts[1].isdigit():
        return None, None
    return parts[0][5:], int(parts[1])


def item_location(hit):
    """An elog entry's address, a SciLog logbook's address, "file:line",
    "file", or "". SciLog has no address for a single post, so a post
    links to its logbook (the citation gives date and author)."""
    if hit.kind == "howto":
        return hit.path  # the document's address, at the section's heading when known
    if hit.kind == "elog":
        logbook, mid = elog_ids(hit.path)
        return f"{ELOG_WEB}/{logbook.replace(' ', '+')}/{mid}" if logbook else ""
    if hit.kind in ("scilog", "note_command") and hit.path.startswith("scilog:"):
        logbook, _post = scilog_ids(hit.path)
        return f"{SCILOG_WEB}/logbooks/{logbook}/dashboard" if logbook else ""
    if not hit.path:
        return ""
    line = _item_line(hit)
    return f"{hit.path}:{line}" if line else hit.path


def _item_line(hit):
    try:
        lines = Path(hit.path).read_text(errors="replace").splitlines()
    except OSError:
        return None
    if hit.kind == "command":
        for n, line in enumerate(lines, 1):
            if '"input"' not in line and '"widget_control"' not in line:
                continue
            try:
                if float(json.loads(line).get("t")) == hit.t:
                    return n
            except Exception:
                continue
        return None
    if hit.kind == "doc":
        heading = hit.context.split(" > ", 1)[-1]
        rx = re.compile(r"^#+\s*" + re.escape(heading) + r"\s*$")
        return next((n for n, line in enumerate(lines, 1) if rx.match(line)), 1)
    if hit.kind == "api":
        parts = hit.context.split(".")
        start = 0
        if not hit.text.startswith("class ") and len(parts) > 1:
            # a method: its class first, then the def below it
            rx = re.compile(r"^class\s+" + re.escape(parts[-2]) + r"\b")
            start = next((n for n, line in enumerate(lines) if rx.match(line)), 0)
        rx = re.compile(r"^\s*(async\s+def|def|class)\s+" + re.escape(parts[-1]) + r"\b")
        return next((n for n, line in enumerate(lines[start:], start + 1) if rx.match(line)), None)
    return None


def item_context(hit, db_path=DEFAULT_DB, around=5):
    """The item in its surroundings, as text: the commands typed before and
    after a command (with what came back), the neighbouring posts of a
    SciLog post or elog entry, the lines around a doc section or definition."""
    where = item_location(hit)
    head = f"{hit.cite()}  {where}".rstrip()
    if hit.kind == "command" and hit.path:
        episodes = _command_episodes(Path(hit.path))
        i = next((n for n, e in enumerate(episodes) if e[4] == hit.t), None)
        if i is None:
            return f"{head}\n(not in {hit.path} any more)"
        out = [head]
        for n in range(max(0, i - around), min(len(episodes), i + around + 1)):
            code, outcome, status, flags, t, _session = episodes[n]
            mark = ">" if n == i else " "
            when = time.strftime("%H:%M:%S", time.localtime(t))
            lines = code.splitlines()
            out.append(f"{mark} {when} {lines[0][:150]}" + "".join(f"\n           {c[:150]}" for c in lines[1:6]))
            shown = flags if status != "ok" else outcome
            if shown:
                out.append(f"           -> {'' if status == 'ok' else status.upper() + ': '}{' '.join(shown.split())[:150]}")
        return "\n".join(out)
    if hit.kind in ("scilog", "elog") or hit.path.startswith("scilog:"):
        if hit.kind == "elog":
            prefix = hit.path.rsplit(":", 1)[0] + ":"
        else:
            logbook, _post = scilog_ids(hit.path)
            prefix = f"scilog:{logbook}:" if logbook else hit.path.rsplit(":", 1)[0] + ":"
        con = _connect(db_path)
        rows = con.execute(
            "SELECT text, context, t, path FROM items WHERE kind = ? AND substr(path, 1, ?) = ? ORDER BY CAST(t AS REAL)",
            ("elog" if hit.kind == "elog" else "scilog", len(prefix), prefix),
        ).fetchall()
        con.close()
        i = next((n for n, r in enumerate(rows) if r[3] == hit.path), None)
        if i is None:
            return f"{head}\n{hit.text}"
        out = [head]
        for n in range(max(0, i - 2), min(len(rows), i + 3)):
            text, context, t, _path = rows[n]
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(t))
            author = context.split(" [", 1)[0]
            body = text if n == i else " ".join(text.split())[:200]
            out.append(f"\n{'>' if n == i else ' '} {when}  {author}\n{body}")
        return "\n".join(out)
    try:
        lines = Path(hit.path).read_text(errors="replace").splitlines() if hit.kind in ("doc", "api") else None
    except OSError:
        lines = None
    line = _item_line(hit) if lines else None
    if line:
        if hit.kind == "doc":
            # the section, up to the next heading
            end = next((n for n in range(line, len(lines)) if lines[n].startswith("#")), len(lines))
            body = lines[line - 1:min(end, line + 60)]
        else:
            body = lines[max(0, line - 3):line + 30]
        return head + "\n" + "\n".join(body)
    return f"{head}\n{hit.text}" + (f"\n\n(from: {hit.context})" if hit.kind == "note_command" and hit.context else "")


def command_shape(code):
    """`att.set_transmission(0.1)` and `att.set_transmission(0.36)` are the
    same command for statistics: numbers -> #, string literals -> '…'."""
    code = re.sub(r"(['\"]).*?\1", "'…'", code)
    return re.sub(r"(?<![\w.])-?\d+(\.\d*)?(e-?\d+)?", "#", code).strip()


def command_outcomes(query=None, db_path=DEFAULT_DB, min_runs=1, limit=30):
    """Per command shape: runs, warnings, errors, last run, and the most
    recent warning/error text -- sorted worst first (share of bad runs).
    `query` narrows to commands containing that text. The answer to "which
    commands gave a bad result, and what did they say"."""
    con = _connect(db_path)
    sql = "SELECT text, status, flags, t FROM items WHERE kind = 'command'"
    rows = con.execute(sql).fetchall()
    con.close()
    stats = {}
    for text, status, flags, t in rows:
        if query and query.lower() not in text.lower():
            continue
        s = stats.setdefault(command_shape(text), {"runs": 0, "warning": 0, "error": 0, "last_t": 0.0, "last_flag": ""})
        s["runs"] += 1
        if status in ("warning", "error"):
            s[status] += 1
            if float(t) >= s.get("last_bad_t", 0):
                s["last_bad_t"], s["last_flag"] = float(t), flags
        s["last_t"] = max(s["last_t"], float(t))
    out = [
        {"command": shape, **{k: v for k, v in s.items() if k != "last_bad_t"}}
        for shape, s in stats.items() if s["runs"] >= min_runs
    ]
    out.sort(key=lambda r: (-(r["warning"] + r["error"]) / r["runs"], -r["runs"]))
    return out[:limit]


PROMPT = """You help users of "eco", the Python control system of the Bernina beamline \
at SwissFEL. Answer the question using ONLY the context below: commands \
users actually ran (each marked ok / WARNING / FAILED, with what came back), \
commands found in logbooks and personal notes, and excerpts of the eco docs. \
Prefer commands marked ok. If the commands relevant to the question often \
gave warnings or failed, say so and quote the warning. Give runnable Python \
where you can, and cite the context items you used by their [tag]. If the \
context does not answer the question, say so -- do not invent device names, \
PVs or functions.

Context:
{context}

Question: {question}
Answer:"""


def _status_label(h):
    return {"ok": "ok", "warning": "WARNING", "error": "FAILED"}[h.status]


def build_prompt(question, hits):
    lines = []
    for h in hits:
        if h.kind == "command":
            flag = f" -- {h.flags}" if h.flags else ""
            lines.append(f"{h.cite()} ({_status_label(h)}{flag}) >>> {h.text}\n    -> {h.context[:200]}")
        elif h.kind == "note_command":
            lines.append(f"{h.cite()} (from notes, outcome unknown) >>> {h.text}")
        else:
            lines.append(f"{h.cite()}\n{h.text[:800]}")
    return PROMPT.format(context="\n\n".join(lines), question=question)


def ask(question, backend=None, k=8, db_path=DEFAULT_DB, since=None, until=None):
    """Answer `question` from the index. Without a backend: the top hits as
    text (stage 1 -- useful on its own). With one: the model's answer,
    followed by the hits it was given, so every claim can be checked."""
    hits = search(question, k=k, db_path=db_path, since=since, until=until)
    hits.sort(key=lambda h: _STATUS_ORDER[h.status])  # stable: what worked first, rank kept within
    if not hits:
        return "Nothing in the command history, logbooks, notes or docs matches that."
    listing = "\n".join(
        f"{h.cite()} {'' if h.ok else f'({_status_label(h).lower()}: {h.flags[:80]}) '}{h.text.splitlines()[0][:160]}"
        for h in hits
    )
    if backend is None:
        return listing
    answer = backend.complete(build_prompt(question, hits))
    return f"{answer.strip()}\n\n-- based on:\n{listing}"


# -- model backends ----------------------------------------------------------------


class LlamaCppBackend:
    """Local, offline model: `pip install llama-cpp-python` and a GGUF file
    (a small instruction-tuned model is enough). Loaded on first use."""

    def __init__(self, model_path, n_ctx=8192, n_threads=None, max_tokens=600):
        self.model_path, self.n_ctx, self.n_threads, self.max_tokens = str(model_path), n_ctx, n_threads, max_tokens
        self._llm = None

    def complete(self, prompt):
        if self._llm is None:
            from llama_cpp import Llama

            self._llm = Llama(model_path=self.model_path, n_ctx=self.n_ctx, n_threads=self.n_threads, verbose=False)
        out = self._llm.create_chat_completion(
            messages=[{"role": "user", "content": prompt}], max_tokens=self.max_tokens, temperature=0.1
        )
        return out["choices"][0]["message"]["content"]


class OpenAICompatibleBackend:
    """Any OpenAI-compatible chat endpoint (llama.cpp's llama-server, vLLM,
    an institute-hosted service). Standard library only.

    `options` go into every request body as they are, e.g.
    {"chat_template_kwargs": {"enable_thinking": False}} for a Qwen model
    on vLLM, or {"reasoning_effort": "low"}. A reasoning model's thinking
    ("reasoning"/"reasoning_content" deltas) is dropped, only the answer
    is returned."""

    def __init__(self, base_url, model, api_key=None, timeout=120, max_tokens=1500, options=None):
        self.base_url, self.model, self.api_key = base_url.rstrip("/"), model, api_key
        self.timeout, self.max_tokens, self.options = timeout, max_tokens, dict(options or {})

    def _request(self, path, body=None):
        import urllib.request

        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers={"Content-Type": "application/json"})
        if self.api_key:
            req.add_header("Authorization", f"Bearer {self.api_key}")
        return urllib.request.urlopen(req, timeout=self.timeout)

    def models(self):
        """Model ids the endpoint offers."""
        with self._request("/models") as r:
            return [m["id"] for m in json.loads(r.read()).get("data", [])]

    def chat(self, messages, on_delta=None, stop=None):
        """The answer to `messages` ([{"role", "content"}, ...]). With
        `on_delta`, the answer is streamed and on_delta(text) is called
        per piece as it arrives. `stop` (a threading.Event) ends a stream
        early; the text so far is returned."""
        body = {"model": self.model, "messages": messages, "max_tokens": self.max_tokens, "temperature": 0.1}
        body.update(self.options)
        if on_delta is None:
            with self._request("/chat/completions", body) as r:
                return json.loads(r.read())["choices"][0]["message"].get("content") or ""
        body["stream"] = True
        parts = []
        with self._request("/chat/completions", body) as r:
            for raw in r:
                if stop is not None and stop.is_set():
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    choices = json.loads(data).get("choices") or [{}]
                except ValueError:
                    continue
                piece = (choices[0].get("delta") or {}).get("content")
                if piece:
                    parts.append(piece)
                    on_delta(piece)
        return "".join(parts)

    def chat_round(self, messages, tools=None, on_delta=None, stop=None):
        """One round with tools the model may call: (text, [tool call]),
        each call {"id", "name", "arguments" (str, JSON)}. The text is
        streamed to on_delta as it comes; tool calls arrive in pieces and
        are put together. tools=None: an ordinary answer, no calls."""
        body = {"model": self.model, "messages": messages, "max_tokens": self.max_tokens,
                "temperature": 0.1, "stream": True}
        body.update(self.options)
        if tools:
            body["tools"] = tools
        parts, calls = [], {}
        with self._request("/chat/completions", body) as r:
            for raw in r:
                if stop is not None and stop.is_set():
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    choices = json.loads(data).get("choices") or [{}]
                except ValueError:
                    continue
                delta = choices[0].get("delta") or {}
                piece = delta.get("content")
                if piece:
                    parts.append(piece)
                    if on_delta:
                        on_delta(piece)
                for tc in delta.get("tool_calls") or ():
                    call = calls.setdefault(tc.get("index", len(calls)), {"id": "", "name": "", "arguments": ""})
                    call["id"] = tc.get("id") or call["id"]
                    fn = tc.get("function") or {}
                    call["name"] += fn.get("name") or ""
                    call["arguments"] += fn.get("arguments") or ""
        return "".join(parts), [calls[i] for i in sorted(calls)]

    def complete(self, prompt):
        return self.chat([{"role": "user", "content": prompt}])
