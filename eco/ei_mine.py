"""eco.ei_mine -- find howto material in the logbooks, with the model, for review.

Much of what people need to know about operating the instrument was written
once into a logbook (elog, SciLog, notes) and never made it into a howto
document. This module finds such entries in the %ei index and turns the
ones a person confirms into dated howtos:

1. candidates(): a cheap score per indexed logbook item for "reads like a
   procedure" (how-to words, numbered steps, commands, "make sure",
   restart/recover/fix ...). No model involved.
2. classify(): the model reads the best candidates in small batches and
   says for each whether it holds a reusable procedure, how sure it is, a
   title, the topic and a draft of the procedure in short steps. Kept in a
   store (SQLite), so a stopped run loses nothing and nothing is asked twice.
3. review: a person ticks what is really useful (checkboxes: ipywidgets in
   a notebook, a Qt dialog where Qt runs, a list in the terminal) and may
   edit the draft. Unticked ones are rejected, or kept for later.
4. export(): accepted drafts become a dated howto index (the format
   eco.logs_ask reads, "howto" kind), dated with the post's own date and
   citing it, so %ei uses them at once; plus a Markdown file to copy into
   the shared howto documents.

`%ei --mine-howtos ...` runs 1-3 (see `ei.py`), `%ei --mine-review` opens
the review again, `%ei --mine-status` counts. Nothing is written anywhere
but the store and the exported files (default ~/.eco/howto).
"""
import json
import re
import sqlite3
import time
from pathlib import Path

from eco import logs_ask

STORE = Path.home() / ".eco" / "howto" / "mining.sqlite"
EXPORT_DB = Path.home() / ".eco" / "howto" / "from_logbooks.sqlite"
EXPORT_MD = Path.home() / ".eco" / "howto" / "from_logbooks.md"
KINDS = ("elog", "scilog", "note")
BATCH = 3
TEXT_LIMIT = 2500  # characters of one item the model reads
#: output budget per batch: a verdict with its draft is ~500 tokens
MAX_TOKENS = 4000

# -- 1. candidates -------------------------------------------------------------------

_WORDS = [
    (r"\bhow ?to\b|\bhowto\b|\bprocedure\b|\binstructions?\b|\brecipe\b|\bchecklist\b", 3.0),
    (r"\b(re)?start(ed|ing)?\b|\breboot(ed)?\b|\brecover(ed|y)?\b|\breset\b|\bpower[- ]?cycl", 1.5),
    (r"\bfix(ed)? (by|with)\b|\bsolved\b|\bsolution\b|\bworkaround\b|\bthe trick\b|\bturned out\b", 2.0),
    (r"\bmake sure\b|\bdon'?t forget\b|\bremember to\b|\bnever\b|\balways\b|\bimportant\b|\bcareful\b", 1.5),
    (r"\bif\b.{0,80}\bthen\b|\bin case\b|\botherwise\b", 1.0),
    (r"\bset ?up\b|\bcalibrat|\balign(ment|ed)?\b|\bconfigur", 0.8),
    (r"\bstep \d|\bfirst\b.{0,200}\bthen\b", 1.0),
]
_WORD_RX = [(re.compile(p, re.I | re.S), w) for p, w in _WORDS]
_NUMBERED_RX = re.compile(r"^\s*(\d+[.)]|[-*•])\s+\S", re.M)
_COMMAND_RX = re.compile(
    r"^\s*(>>>|\$ |caput |caget |ssh |systemctl |sudo |cd |python |ipython |%\w+)|\w+\.\w+\(.*\)", re.M
)
_RUNLOG_RX = re.compile(r"^\s*(run|scan|acq)\s*\d+\b", re.I)


def howto_score(text):
    """How much `text` reads like a procedure: 0 = not at all, ~10 = very."""
    n = len(text)
    if n < 120:
        return 0.0
    score = sum(w for rx, w in _WORD_RX if rx.search(text))
    steps = len(_NUMBERED_RX.findall(text))
    score += min(steps, 8) * 0.4 if steps >= 2 else 0.0
    score += min(len(_COMMAND_RX.findall(text)), 5) * 0.5
    if n > 6000:
        score *= 0.7  # long reports: rarely one procedure
    if _RUNLOG_RX.match(text):
        score *= 0.3  # "Run 1684: temperature_dependence_028" and alike
    return round(score, 2)


def candidates(db_path=logs_ask.DEFAULT_DB, kinds=KINDS, since=None, until=None, contains=None, pgroup=None,
               limit=200, min_score=2.0, store=None):
    """The `limit` best-scoring logbook items not yet in the store, as dicts
    (path, kind, t, context, text, score, link). pgroup / contains: only
    items whose context names that pgroup / whose text or context has that
    word."""
    done = _done_paths(store)
    con = logs_ask._connect(db_path)
    q = f"SELECT text, context, kind, t, source, path FROM items WHERE kind IN ({','.join('?' * len(kinds))})"
    rows = con.execute(q, tuple(kinds)).fetchall()
    con.close()
    out = []
    for text, context, kind, t, source, path in rows:
        t = float(t or 0)
        key = path or f"{source}:{t}:{hash(text)}"
        if key in done:
            continue
        if (since is not None and t < since) or (until is not None and t > until):
            continue
        if pgroup and pgroup not in (context or ""):
            continue
        if contains and contains.lower() not in f"{text}\n{context}".lower():
            continue
        score = howto_score(text or "")
        if score < min_score:
            continue
        hit = logs_ask.Hit(kind, text, context, "ok", "", t, source, score, path or "")
        out.append({"path": key, "kind": kind, "t": t, "context": context or "", "text": text,
                    "score": score, "link": logs_ask.item_location(hit) if path else "", "cite": hit.cite()})
    out.sort(key=lambda c: -c["score"])
    return out[:limit]


# -- the store -----------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS candidates(
  path TEXT PRIMARY KEY, kind TEXT, t REAL, context TEXT, text TEXT, score REAL, link TEXT, cite TEXT,
  howto INT, confidence REAL, title TEXT, topic TEXT, draft TEXT, why TEXT, model TEXT, classified REAL,
  decision TEXT DEFAULT '', decided REAL, edited_draft TEXT);
"""


def _store(path=None):
    path = Path(path or STORE)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.executescript(_SCHEMA)
    return con


def _done_paths(store):
    if not Path(store or STORE).exists():
        return set()
    con = _store(store)
    rows = {r[0] for r in con.execute("SELECT path FROM candidates")}
    con.close()
    return rows


# -- 2. the model --------------------------------------------------------------------

PROMPT = """\
You help to collect operating knowledge of a scientific instrument (an X-ray \
free-electron-laser beamline) into howto documents. You get logbook entries. \
For each, decide whether it contains a REUSABLE procedure or piece of know-how \
that someone operating the instrument later would want in a howto: how to do, \
set up, recover, restart, align, calibrate or fix something, or a pitfall to \
avoid. A plain record of what was measured, a one-off status, a run list, a \
question without its answer, or a shift summary without a procedure is NOT one.

Answer with a JSON array only, one object per entry, in the order given:
[{"id": <the entry's id>, "howto": true|false, "confidence": 0.0-1.0,
  "title": "How to ... (short, specific)", "topic": "device or system, short",
  "draft": "the procedure as short Markdown steps, only what the entry says, \
keep commands, names and values exactly", "why": "one short sentence"}]
For "howto": false, give "why" and leave title, topic and draft empty. Never \
invent steps, names or values that are not in the entry."""


def _batch_message(items):
    parts = []
    for i, c in enumerate(items, 1):
        when = time.strftime("%Y-%m-%d", time.localtime(c["t"])) if c["t"] else "undated"
        parts.append(f"--- entry id {i} ({c['kind']}, {when}, {c['context'][:150]})\n{c['text'][:TEXT_LIMIT]}")
    return "\n\n".join(parts)


def _objects(text):
    """The complete JSON objects in `text`, also from an answer cut off
    in the middle (the objects before the cut are kept)."""
    dec, out, i = json.JSONDecoder(), [], 0
    while True:
        i = text.find("{", i)
        if i < 0:
            return out
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        if isinstance(obj, dict):
            out.append(obj)
        i = end


def _parse(text, n):
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    m = re.search(r"\[.*\]", text, re.S)
    try:
        data = json.loads(m.group(0)) if m else None
    except ValueError:
        data = None
    if not isinstance(data, list):
        data = [d for d in _objects(text) if "id" in d] or None
    if not isinstance(data, list):
        return None
    out = {}
    for d in data:
        if isinstance(d, dict):
            try:
                i = int(d.get("id"))
            except (TypeError, ValueError):
                continue
            if 1 <= i <= n:
                out[i] = d
    return out


def classify(backend, cands, store=None, model="", batch=BATCH, report=print, should_stop=None):
    """Let the model judge `cands` (from candidates()) in batches; every
    judged one is stored at once. Returns (judged, found howtos)."""
    con = _store(store)
    judged = found = 0
    old_budget = getattr(backend, "max_tokens", None)
    if old_budget is not None:
        backend.max_tokens = max(old_budget, MAX_TOKENS)
    try:
        for start in range(0, len(cands), batch):
            if should_stop and should_stop():
                break
            items = cands[start:start + batch]
            msgs = [{"role": "system", "content": PROMPT}, {"role": "user", "content": _batch_message(items)}]
            try:
                result = _parse(backend.chat(msgs), len(items))
            except Exception as exc:
                if report:
                    report(f"eco.ei: the model failed on a batch ({type(exc).__name__}: {str(exc)[:120]}); skipped")
                continue
            if result is None:
                if report:
                    report("eco.ei: no usable answer for a batch; skipped (asked again next time)")
                continue
            with con:
                for i, c in enumerate(items, 1):
                    d = result.get(i)
                    if d is None:
                        continue  # not judged: asked again next time
                    howto = bool(d.get("howto"))
                    try:
                        conf = max(0.0, min(1.0, float(d.get("confidence", 0.5))))
                    except (TypeError, ValueError):
                        conf = 0.5
                    con.execute(
                        "INSERT OR REPLACE INTO candidates (path, kind, t, context, text, score, link, cite, howto,"
                        " confidence, title, topic, draft, why, model, classified, decision)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (c["path"], c["kind"], c["t"], c["context"], c["text"], c["score"], c["link"], c["cite"],
                         int(howto), conf, str(d.get("title") or "").strip(), str(d.get("topic") or "").strip(),
                         str(d.get("draft") or "").strip(), str(d.get("why") or "").strip(), model, time.time(),
                         "" if howto else "not_howto"),
                    )
                    judged += 1
                    found += howto
            if report:
                report(f"eco.ei: {min(start + batch, len(cands))}/{len(cands)} read, {found} possible howtos so far")
    finally:
        con.close()
        if old_budget is not None:
            backend.max_tokens = old_budget
    return judged, found


# -- 3. review -----------------------------------------------------------------------


def pending(store=None, min_confidence=0.0, include_later=True):
    """Judged howtos without a decision (and those kept for later), best first, as dicts."""
    if not Path(store or STORE).exists():
        return []
    con = _store(store)
    con.row_factory = sqlite3.Row
    decisions = ("", "later") if include_later else ("",)
    rows = con.execute(
        f"SELECT * FROM candidates WHERE howto = 1 AND decision IN ({','.join('?' * len(decisions))})"
        " AND confidence >= ? ORDER BY confidence DESC, score DESC", (*decisions, min_confidence),
    ).fetchall()
    con.close()
    return [dict(r) for r in rows]


def decide(decisions, store=None):
    """decisions: {path: ("accepted" | "rejected" | "later", edited draft or None)}."""
    con = _store(store)
    with con:
        for path, (decision, draft) in decisions.items():
            con.execute("UPDATE candidates SET decision = ?, decided = ?, edited_draft = COALESCE(?, edited_draft)"
                        " WHERE path = ?", (decision, time.time(), draft, path))
    con.close()


def status(store=None):
    """{decision or "unreviewed" or "not_howto": count}."""
    if not Path(store or STORE).exists():
        return {}
    con = _store(store)
    rows = con.execute("SELECT howto, decision, count(*) FROM candidates GROUP BY howto, decision").fetchall()
    con.close()
    out = {}
    for howto, decision, n in rows:
        key = decision or ("unreviewed" if howto else "not_howto")
        out[key] = out.get(key, 0) + n
    return out


def _day(t):
    return time.strftime("%Y-%m-%d", time.localtime(t)) if t else "undated"


def card(c):
    """One candidate as text: title, topic, source, draft."""
    return (f"{c['title'] or '(no title)'}  [{c['topic'] or '-'}]  confidence {c['confidence']:.0%}\n"
            f"from {c['cite']}{'  ' + c['link'] if c['link'] else ''}\n\n{c['edited_draft'] or c['draft']}")


def review_terminal(cands, store=None, input_fn=input, out=print):
    """Checkbox list in the terminal (prompt_toolkit); a numbered list with
    input() where that is not possible. Ticked: accepted, the rest: rejected,
    or kept for later when the dialog is cancelled."""
    if not cands:
        out("eco.ei: nothing to review")
        return {}
    chosen = None
    if input_fn is input:
        try:
            from prompt_toolkit.shortcuts import checkboxlist_dialog

            values = [(c["path"], f"{c['title'] or '(no title)'} [{c['topic'] or '-'}] "
                                  f"{_day(c['t'])} {c['confidence']:.0%}") for c in cands]
            for c in cands:
                out("\n" + "-" * 70 + "\n" + card(c))
            chosen = checkboxlist_dialog(
                title="Howtos found in the logbooks",
                text="Tick the ones worth keeping as a howto (drafts are printed above). "
                     "OK: ticked accepted, others rejected. Cancel: decide later.",
                values=values,
            ).run()
            if chosen is None:
                return {}
            chosen = set(chosen)
        except Exception:
            chosen = None
    if chosen is None:
        for n, c in enumerate(cands, 1):
            out(f"\n[{n}] " + card(c))
        answer = input_fn("\nAccept which (e.g. 1,3-5; 'none'; empty: decide later)? ").strip().lower()
        if not answer:
            return {}
        chosen = set()
        if answer != "none":
            for part in answer.replace(" ", "").split(","):
                a, _, b = part.partition("-")
                if a.isdigit():
                    for k in range(int(a), int(b or a) + 1):
                        if 1 <= k <= len(cands):
                            chosen.add(cands[k - 1]["path"])
    decisions = {c["path"]: ("accepted" if c["path"] in chosen else "rejected", None) for c in cands}
    decide(decisions, store)
    return decisions


def review_widget(cands, store=None, on_done=None):
    """ipywidgets: a checkbox, the draft (editable) and the source per
    candidate, and Save / Later buttons. Returns the widget."""
    import ipywidgets as w

    rows, boxes, drafts = [], {}, {}
    for c in cands:
        box = w.Checkbox(value=c["confidence"] >= 0.7, description="", indent=False, layout=w.Layout(width="28px"))
        head = w.HTML(f"<b>{_esc(c['title'] or '(no title)')}</b> &nbsp;[{_esc(c['topic'] or '-')}] &nbsp;"
                      f"{c['confidence']:.0%} &nbsp;<small>{_esc(c['cite'])}"
                      + (f" <a href='{_esc(c['link'])}' target='_blank'>open</a>" if c["link"] else "") + "</small>")
        draft = w.Textarea(value=c["edited_draft"] or c["draft"], layout=w.Layout(width="100%", height="120px"))
        source = w.Accordion(children=[w.HTML(f"<pre style='white-space:pre-wrap'>{_esc(c['text'][:4000])}</pre>")])
        source.set_title(0, "the logbook entry")
        source.selected_index = None
        boxes[c["path"]], drafts[c["path"]] = box, draft
        rows.append(w.VBox([w.HBox([box, head]), draft, source]))
    msg = w.HTML()
    save = w.Button(description="Save: ticked accepted, rest rejected", button_style="primary",
                    layout=w.Layout(width="auto"))
    later = w.Button(description="Keep all for later", layout=w.Layout(width="auto"))

    def _save(_b):
        decisions = {p: ("accepted" if boxes[p].value else "rejected",
                         drafts[p].value if boxes[p].value else None) for p in boxes}
        decide(decisions, store)
        n = sum(d[0] == "accepted" for d in decisions.values())
        msg.value = f"saved: {n} accepted, {len(decisions) - n} rejected -- `%ei --mine-export` writes them out"
        if on_done:
            on_done(decisions)

    def _later(_b):
        decide({p: ("later", None) for p in boxes}, store)
        msg.value = "kept for later: `%ei --mine-review` shows them again"

    save.on_click(_save)
    later.on_click(_later)
    return w.VBox([w.HTML(f"<h4>{len(cands)} possible howtos from the logbooks</h4>"), *rows,
                   w.HBox([save, later]), msg])


def review_qt(cands, store=None, parent=None):
    """A modal Qt dialog: checkable list, the editable draft and the source
    of the selected one, Save / Later. Returns the decisions ({} for later)."""
    from qtpy import QtCore, QtWidgets

    dlg = QtWidgets.QDialog(parent)
    dlg.setWindowTitle(f"Howtos found in the logbooks ({len(cands)})")
    dlg.resize(1100, 700)
    lst = QtWidgets.QListWidget()
    draft = QtWidgets.QPlainTextEdit()
    source = QtWidgets.QTextBrowser()
    source.setOpenExternalLinks(True)
    edits = {}
    for c in cands:
        item = QtWidgets.QListWidgetItem(f"{c['title'] or '(no title)'}  [{c['topic'] or '-'}]  "
                                         f"{_day(c['t'])}  {c['confidence']:.0%}")
        item.setFlags(item.flags() | QtCore.Qt.ItemIsUserCheckable)
        item.setCheckState(QtCore.Qt.Checked if c["confidence"] >= 0.7 else QtCore.Qt.Unchecked)
        item.setData(QtCore.Qt.UserRole, c["path"])
        lst.addItem(item)
    by_path = {c["path"]: c for c in cands}
    current = {"path": None}

    def show(row):
        if current["path"] is not None:
            edits[current["path"]] = draft.toPlainText()
        if row < 0:
            return
        c = by_path[lst.item(row).data(QtCore.Qt.UserRole)]
        current["path"] = c["path"]
        draft.setPlainText(edits.get(c["path"], c["edited_draft"] or c["draft"]))
        link = f"<a href='{_esc(c['link'])}'>{_esc(c['link'])}</a><br>" if c["link"] else ""
        source.setHtml(f"<b>{_esc(c['cite'])}</b><br>{link}<pre style='white-space:pre-wrap'>{_esc(c['text'])}</pre>")

    lst.currentRowChanged.connect(show)
    right = QtWidgets.QSplitter(QtCore.Qt.Vertical)
    for label, widget in (("Draft (edit before accepting)", draft), ("Logbook entry", source)):
        box = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(QtWidgets.QLabel(label))
        lay.addWidget(widget)
        right.addWidget(box)
    split = QtWidgets.QSplitter()
    split.addWidget(lst)
    split.addWidget(right)
    split.setSizes([450, 650])
    buttons = QtWidgets.QDialogButtonBox()
    save = buttons.addButton("Save: ticked accepted, rest rejected", QtWidgets.QDialogButtonBox.AcceptRole)
    buttons.addButton("Keep all for later", QtWidgets.QDialogButtonBox.RejectRole)
    buttons.accepted.connect(dlg.accept)
    buttons.rejected.connect(dlg.reject)
    lay = QtWidgets.QVBoxLayout(dlg)
    lay.addWidget(QtWidgets.QLabel("Tick what is worth keeping as a howto; select one to see and edit its draft."))
    lay.addWidget(split)
    lay.addWidget(buttons)
    save.setDefault(True)
    if cands:
        lst.setCurrentRow(0)
    if not dlg.exec_():
        decide({c["path"]: ("later", None) for c in cands}, store)
        return {}
    show(-1)  # keep the draft being edited
    decisions = {}
    for i in range(lst.count()):
        item = lst.item(i)
        path = item.data(QtCore.Qt.UserRole)
        ok = item.checkState() == QtCore.Qt.Checked
        decisions[path] = ("accepted" if ok else "rejected", edits.get(path) if ok else None)
    decide(decisions, store)
    return decisions


def _esc(text):
    import html

    return html.escape(str(text or ""), quote=True)


# -- 4. export -----------------------------------------------------------------------


def accepted(store=None):
    if not Path(store or STORE).exists():
        return []
    con = _store(store)
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM candidates WHERE decision = 'accepted' ORDER BY topic, t")]
    con.close()
    return rows


def export(store=None, db_path=None, md_path=None):
    """Write the accepted howtos as a dated howto index (eco.logs_ask
    format) and as Markdown, grouped by topic. Returns how many."""
    rows = accepted(store)
    db_path, md_path = Path(db_path or EXPORT_DB), Path(md_path or EXPORT_MD)
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = db_path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(str(tmp))
    con.executescript("""
        CREATE TABLE sections(id INTEGER PRIMARY KEY, title TEXT, heading_path TEXT, link TEXT, text TEXT,
          written TEXT, last_changed TEXT, authors TEXT, source TEXT);
        CREATE VIRTUAL TABLE sections_fts USING fts5(title, heading_path, text);
    """)
    md = ["# Howtos found in the logbooks", "",
          "Drafts accepted in `%ei --mine-review`, each from one logbook entry (cited).", ""]
    topic = None
    for n, r in enumerate(rows, 1):
        when = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(r["t"])) if r["t"] else ""
        draft = r["edited_draft"] or r["draft"]
        text = f"{draft}\n\n(from {r['cite']})"
        title = f"Logbooks: {r['topic'] or 'general'}"
        con.execute("INSERT INTO sections VALUES (?,?,?,?,?,?,?,?,?)",
                    (n, title, r["title"], r["link"], text, when, when, r["context"].split(" [", 1)[0], r["path"]))
        con.execute("INSERT INTO sections_fts(rowid, title, heading_path, text) VALUES (?,?,?,?)",
                    (n, title, r["title"], text))
        if r["topic"] != topic:
            topic = r["topic"]
            md += [f"## {topic or 'General'}", ""]
        md += [f"### {r['title']}", "", f"*{_day(r['t'])}, from {r['cite']}*"
               + (f" -- <{r['link']}>" if r["link"] else ""), "", draft, ""]
    con.commit()
    con.close()
    tmp.replace(db_path)
    md_path.write_text("\n".join(md) + "\n")
    return len(rows)
