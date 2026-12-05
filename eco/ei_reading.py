"""eco.ei_reading -- %ei reads a question before it answers, and asks back.

A beamline question is often several tasks in one sentence ("scan the I0
normalized ROI of det_diff against the angle and bin it by mon_opt's
xpos"), with words that can mean more than one thing in eco. Answering it
straight away means silently picking one reading. So for such questions
%ei first asks the model to *read* the question (READING_PROMPT): split it
into pieces, ground each in eco and escape, list candidates and missing
values, what can happen live and what only after the run, what goes wrong
with real data, what the result is for, and the shape of the answer. The
model returns its open points, each of one kind:

* "ask"       -- only this user can say (which angle, which ROI, what for).
                 Asked in the terminal before answering, with a default.
* "assume"    -- a sensible default exists: stated in the answer, then used.
* "guideline" -- should be the same for everyone, but nothing settles it
                 yet (ratio of sums or mean of ratios?). Answered with its
                 default *and* logged for eco's maintainers
                 (GUIDELINE_LOG, `%ei --guidelines`). Once settled, the
                 decision goes into a guide (eco/ei_packs), and from then on
                 the model states it instead of asking: the prompt says a
                 point a guide settles is not a question.

Simple questions are not read (needs_reading): "how do I set the
attenuator to 10%" goes straight to the answer as before. Config
"ask_back": "auto" (default), true (read every question) or false (never);
`%ei -a ...` reads this one, `%ei -d ...` answers directly.

Nothing here runs code or moves anything; the reading is one more model
call (with the same read-only lookups as an answer) before the answer.
"""
import getpass
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

GUIDELINE_LOG = Path.home() / ".eco" / "ei_guideline_questions.jsonl"

KINDS = ("ask", "assume", "guideline")

READING_PROMPT = """\
Before answering, read the question. Do not answer it yet.

A beamline question is often several tasks in one sentence, with words that \
can mean more than one thing in eco. Find out what has to be decided before \
a correct answer can be written, and who decides it. Use the lookups \
(describe, search) to ground every word in what eco and escape actually \
have; never guess a name.

1. Pieces: each device, signal, quantity, operation (scan, normalize, bin, \
fit, ...) and number in the question, and what it maps to in eco or escape \
(a namespace name, a component, a channel, a function).
2. Candidates: where a piece maps to more than one thing (several axes could \
be "the angle", a detector has several ROIs, two monitors measure I0), list \
them. Where it maps to nothing, say so.
3. Missing values: numbers or choices the code needs that the question does \
not give (range, steps, shots, bins, which ROI).
4. When and where: can each operation happen live during the scan in eco, \
only afterwards from the recorded data in escape, or not at all today? What \
has to be recorded or set up beforehand for the later steps?
5. Physics and data: what goes wrong with real data -- normalization (ratio \
of sums or mean of ratios, shots without beam, offsets), binning (crossing \
with the scan steps, empty bins), units and calibration, jitter vs drift, \
matching shots by pulse id.
6. Intent: what does the user most likely want to learn? Is there a better \
follow-up than what was literally asked?
7. Shape: one answer, or the scan first and the analysis after?

Sort every open point into one kind:
- "ask": only this user can say (their sample, their intent, their numbers);
- "assume": there is a sensible default -- give it;
- "guideline": the docs and guides do not settle it, but it should be the \
same for everyone (a convention, a default, which method is right). Give \
the default you would use.
A point that the maintainers' guides above settle is not a question: \
follow the guide. Leave out points whose answer would not change the code \
or its meaning. Ask at most 4 "ask" questions; a simple question may have \
none at all.

Answer with JSON only:
{"pieces": [{"phrase": "...", "maps_to": ["..."], "sure": true}],
 "steps": [{"what": "...", "when": "live" | "after" | "not possible", "needs": ["..."]}],
 "questions": [{"kind": "ask" | "assume" | "guideline", "question": "...", \
"default": "...", "why": "one sentence"}]}
Each question one sentence, the most important first.
"""

# words that name an operation or a relation between quantities; a question
# with several of them is several tasks in one
_OPERATIONS = {
    "scan", "scans", "scanning", "mesh", "normalize", "normalized", "normalise", "normalised",
    "normalizing", "bin", "binned", "binning", "bins", "fit", "fitted", "fitting", "average",
    "averaged", "plot", "plotted", "correlate", "correlated", "correlation", "filter", "filtered",
    "histogram", "integrate", "integrated", "subtract", "subtracted", "divide", "divided", "ratio",
    "against", "versus", "vs", "per", "load", "analyse", "analyze", "compare", "record", "recorded",
    "while", "correct", "corrected", "calibrate", "align", "optimize", "optimise", "sort", "sorted",
}


def needs_reading(question, mode="auto", follow_up=False):
    """True if the question should be read before it is answered: mode
    True/"always" always, False/"never" never; "auto" when it names at
    least two operations or relations (scan ... against ... bin) and is not
    a short follow-up (which may well be the answer to a question asked
    back)."""
    if mode in (True, "always", "on"):
        return True
    if mode in (False, None, "never", "off"):
        return False
    words = re.findall(r"[a-z]+", question.lower())
    if follow_up and len(words) < 10:
        return False
    ops = {w for w in words if w in _OPERATIONS}
    return len(words) >= 8 and len(ops) >= 2


@dataclass
class Question:
    kind: str
    question: str
    default: str = ""
    why: str = ""
    #: what the user said ("" if nothing: then the default applies)
    answer: str = ""

    @property
    def settled(self):
        return self.answer or self.default


@dataclass
class Reading:
    pieces: list = field(default_factory=list)
    steps: list = field(default_factory=list)
    questions: list = field(default_factory=list)
    seconds: float = 0.0
    tool_calls: list = field(default_factory=list)

    def of_kind(self, kind):
        return [q for q in self.questions if q.kind == kind]

    def search_terms(self):
        """Words to search the index for, one query per piece: the phrase and
        what it maps to (for the extra retrieval per piece)."""
        out = []
        for p in self.pieces:
            terms = [str(p.get("phrase", ""))] + [str(m) for m in p.get("maps_to", []) or []]
            query = " ".join(t for t in terms if t).strip()
            if query:
                out.append(query)
        for s in self.steps:
            if s.get("when") == "after" and s.get("what"):
                out.append(str(s["what"]))
        return out

    def has_after(self):
        return any(s.get("when") == "after" for s in self.steps)

    def note(self):
        """What the answer is told: the steps, the user's answers and the
        assumptions, and how to start the answer."""
        lines = ["Before this answer, the question was read (by you) and clarified:"]
        for s in self.steps:
            needs = ", ".join(s.get("needs", []) or [])
            lines.append(f"- step: {s.get('what', '')} [{s.get('when', '')}]" + (f" -- needs {needs}" if needs else ""))
        for q in self.questions:
            if q.answer:
                lines.append(f"- asked: {q.question} -> the user answered: {q.answer}")
            elif q.default:
                lines.append(f"- {'asked, no answer' if q.kind == 'ask' else q.kind}: {q.question} -> assumed: {q.default}")
            else:
                lines.append(f"- open: {q.question} -> choose the most likely reading, say which, name the alternative")
        lines.append(
            "Answer with that reading. Start with one short line per assumption you rely on "
            "(\"Assumed: ...\"). Where the answer needs both a scan and an analysis, give them as "
            "separate code blocks, the scan first. Say plainly what cannot be done live today and "
            "what has to be recorded for the later steps."
        )
        return "\n".join(lines)

    def summary(self):
        """The user's answers and assumptions, one line each, for the
        conversation history (so a follow-up knows them)."""
        return "; ".join(f"{q.question} -> {q.settled}" for q in self.questions if q.settled)


def parse(text):
    """A Reading from the model's reply, or None if it holds no usable JSON."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    questions = []
    for q in data.get("questions", []) or []:
        if not isinstance(q, dict) or not str(q.get("question", "")).strip():
            continue
        kind = str(q.get("kind", "assume")).strip().lower()
        questions.append(Question(
            kind=kind if kind in KINDS else "assume",
            question=str(q["question"]).strip(),
            default="" if q.get("default") in (None, "null") else str(q.get("default")).strip(),
            why=str(q.get("why") or "").strip(),
        ))
    pieces = [p for p in data.get("pieces", []) or [] if isinstance(p, dict)]
    steps = [s for s in data.get("steps", []) or [] if isinstance(s, dict)]
    return Reading(pieces=pieces, steps=steps, questions=questions)


def log_guidelines(reading, question, path=None, model=""):
    """Append the reading's "guideline" questions to the maintainers' list
    (JSON lines, private to the account). Never raises."""
    rows = reading.of_kind("guideline")
    if not rows:
        return 0
    path = Path(path or GUIDELINE_LOG)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            user = getpass.getuser()
        except Exception:
            user = ""
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            for q in rows:
                f.write(json.dumps({
                    "t": time.strftime("%Y-%m-%d %H:%M:%S"), "user": user, "model": model,
                    "question": question, "guideline": q.question, "default": q.default, "why": q.why,
                }) + "\n")
        return len(rows)
    except OSError:
        return 0


def read_guidelines(path=None):
    """The logged guideline questions, oldest first."""
    path = Path(path or GUIDELINE_LOG)
    out = []
    try:
        with open(path) as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def guidelines_report(rows, limit=40):
    """The logged guideline questions, newest first, with the question that
    raised each and the default that was used."""
    if not rows:
        return ("eco.ei: no guideline questions logged yet. They come from questions %ei reads "
                "before answering, when nothing in the guides settles a point.")
    lines = [f"eco.ei: {len(rows)} guideline question(s) for eco's maintainers ({GUIDELINE_LOG}); "
             "settle one by writing the decision into a guide (eco/ei_packs)."]
    for r in rows[::-1][:limit]:
        lines.append(f"- {r.get('guideline', '')}")
        lines.append(f"    default used: {r.get('default') or '-'}   ({r.get('t', '')}, from: {r.get('question', '')[:80]})")
    return "\n".join(lines)


def ask_in_terminal(reading, input_fn=input, write=print):
    """Show the reading's "ask" questions and collect the answers: Enter
    takes the default, q (or Ctrl-D) stops. Sets Question.answer; returns
    False if the user stopped, else True. The "assume" and "guideline"
    points are listed below, so the user sees them before the answer."""
    asks = reading.of_kind("ask")
    others = [q for q in reading.questions if q.kind != "ask" and q.default]
    if not asks and not others:
        return True
    if asks:
        write(f"eco.ei: before answering, {len(asks)} question{'s' if len(asks) > 1 else ''} "
              "(Enter takes the default, q stops):")
    for i, q in enumerate(asks, 1):
        write(f"  {i}. {q.question}" + (f"  [{q.default}]" if q.default else ""))
        try:
            reply = input_fn("     > ").strip()
        except EOFError:
            return False
        if reply.lower() in ("q", "quit", "stop"):
            return False
        q.answer = reply
    if others:
        write("eco.ei: assumed: " + "; ".join(f"{q.question.rstrip('?')}: {q.default}" for q in others))
    return True
