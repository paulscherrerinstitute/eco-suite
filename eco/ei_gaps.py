"""eco.ei_gaps -- what %ei could not answer well, and why: a log to improve it.

Every answer leaves signals that cost nothing to collect (``signals``):
nothing in the index matched, the code still does not fit eco after the
correction round, lookups found nothing, the lookup budget ran out, the
question read as "not possible today", the answer itself says something
does not exist, the user asked the same thing again in other words, or the
user flagged the answer (``%ei --flag [note]``).

When a signal fires, the model is asked once more, in the background after
the answer is shown, to assess the answer (``ASSESS_PROMPT``): how good it
is, the likely reason, and what is *missing* -- a function or option in
eco or escape, a doc, a maintainers' guide (eco/ei_packs), a lookup tool,
data in the index, or a different kind of model -- and what a maintainer
should do. Signals and assessment go to GAP_LOG (JSON lines, private to the
account); ``%ei --gaps`` shows them grouped by what is missing, the most
frequent first.

Config ``"gap_log"``: "auto" (default; assess answers with a signal),
true (assess every answer), "signals" (log signals only, no extra model
call), false (off). Nothing here moves or runs anything; the assessment is
one model call without lookups.
"""
import getpass
import json
import os
import re
import threading
import time
from collections import Counter
from pathlib import Path

GAP_LOG = Path.home() / ".eco" / "ei_gaps.jsonl"


def log_path(path=None):
    """Where the log is: *path*, else $ECO_EI_GAP_LOG, else GAP_LOG; None
    when $ECO_EI_GAP_LOG is "off" (the test suite sets that)."""
    env = os.environ.get("ECO_EI_GAP_LOG", "")
    if path:
        return Path(path)
    if env.lower() == "off":
        return None
    return Path(env) if env else GAP_LOG

MISSING_KINDS = ("function", "doc", "guide", "tool", "data", "model", "other")

ASSESS_PROMPT = """\
You assess an answer of eco's assistant (%ei) for eco's maintainers, who \
want to make the assistant better. Below: the user's question, signals the \
assistant noticed while answering, the lookups it made, and its answer.

Judge honestly whether the answer would let a beamline user do what they \
asked, correctly and with eco as it is. Then say why it fell short and what \
is missing. Kinds of missing things:
- "function": a function, option or device feature that eco or escape does \
not have and should (e.g. a scan option, a counter mode);
- "doc": eco has it, but no doc or docstring explains it findably;
- "guide": a maintainers' guide (eco/ei_packs) should state a convention or \
the right call, so the model stops guessing;
- "tool": a lookup the assistant lacks (e.g. reading a run's channel list, \
a device's live status);
- "data": something the index lacks (logbooks, examples, notes);
- "model": the model was the limit (reasoning, context length, code, \
images) -- say what kind of model would do better;
- "other".

Answer with JSON only:
{"quality": "good" | "partial" | "poor",
 "reason": "one sentence: the main reason it fell short (or why it is fine)",
 "missing": [{"kind": "function" | "doc" | "guide" | "tool" | "data" | "model" | "other",
              "what": "short name", "why": "one sentence"}],
 "suggestion": "one sentence: what a maintainer should do first"}
"""

# an answer saying eco lacks something
_LACK_RX = re.compile(
    r"\b(does not exist|doesn't exist|is not possible|isn't possible|not possible (today|live|in eco)|"
    r"there is no (function|option|way|method|command)|eco (has no|does not have|doesn't have|cannot|can't)|"
    r"not (yet )?(supported|implemented)|I (could not|couldn't|cannot|can't) find|I'm not sure|I am not sure|"
    r"no (such|matching) (function|option|channel|device))\b",
    re.I,
)
# a lookup result that found nothing
_EMPTY_RX = re.compile(r"\b(no (match|matches|results?)|not found|nothing (found|matches)|unknown name|"
                       r"has no attribute|error:)", re.I)


def _words(text):
    return set(re.findall(r"[a-z0-9_]{3,}", (text or "").lower()))


def similar(a, b):
    """Word overlap of two questions (Jaccard), 0..1."""
    wa, wb = _words(a), _words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def signals(answer, history=(), budget=None):
    """The cheap signals of an Answer (eco.ei.Answer): a list of short
    strings, empty when nothing points at a weak answer."""
    out = []
    if not answer.hits:
        out.append("no context: nothing in the index matched")
    if answer.problems:
        out.append(f"code does not fit eco after {'the correction' if answer.revised else 'the check'}: "
                   + "; ".join(str(p) for p in answer.problems[:4]))
    calls = answer.tool_calls or []
    empty = [c for c in calls if len(c) > 2 and _EMPTY_RX.search(str(c[2])[:400])]
    if empty:
        out.append(f"{len(empty)} lookup(s) found nothing: "
                   + ", ".join(f"{c[0]}({str(c[1])[:60]})" for c in empty[:4]))
    if budget and len(calls) >= budget:
        out.append(f"lookup budget used up ({len(calls)})")
    reading = answer.reading
    if reading is not None:
        gaps = [s.get("what", "") for s in reading.steps if s.get("when") == "not possible"]
        if gaps:
            out.append("read as not possible today: " + "; ".join(gaps[:4]))
        unsure = [p.get("phrase", "") for p in reading.pieces if p.get("maps_to") in ([], None)]
        if unsure:
            out.append("pieces that map to nothing in eco: " + ", ".join(unsure[:4]))
    m = _LACK_RX.search(answer.text or "")
    if m:
        start = max(0, m.start() - 60)
        out.append("the answer says: ..." + (answer.text[start:m.end() + 60]).replace("\n", " ") + "...")
    if answer.text in ("(stopped before answering)", "(stopped before the model was asked)"):
        out.append("stopped by the user")
    return out


def assess(backend, answer, sigs, model=""):
    """The model's assessment (dict) of a weak answer, or {"error": ...}."""
    calls = "\n".join(f"- {c[0]}({str(c[1])[:120]}) -> {str(c[2])[:200]!r}" for c in (answer.tool_calls or [])
                      if len(c) > 2) or "(none)"
    user = (f"Question:\n{answer.question}\n\nSignals:\n" + "\n".join(f"- {s}" for s in sigs)
            + f"\n\nModel that answered: {model}\n\nLookups:\n{calls}\n\nAnswer:\n{(answer.text or '')[:6000]}")
    try:
        text = backend.chat([{"role": "system", "content": ASSESS_PROMPT}, {"role": "user", "content": user}])
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    m = re.search(r"\{.*\}", text, re.S)
    try:
        data = json.loads(m.group(0)) if m else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return {"error": "no usable JSON", "raw": text[:500]}
    missing = []
    for x in data.get("missing", []) or []:
        if isinstance(x, dict) and str(x.get("what", "")).strip():
            kind = str(x.get("kind", "other")).lower()
            missing.append({"kind": kind if kind in MISSING_KINDS else "other",
                            "what": str(x["what"]).strip(), "why": str(x.get("why") or "").strip()})
    quality = str(data.get("quality", "")).lower()
    return {"quality": quality if quality in ("good", "partial", "poor") else "partial",
            "reason": str(data.get("reason") or "").strip(), "missing": missing,
            "suggestion": str(data.get("suggestion") or "").strip()}


def write(row, path=None):
    """Append one row to the gap log (private to the account). Never raises."""
    path = log_path(path)
    if path is None:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps(row, default=str) + "\n")
        return True
    except OSError:
        return False


def record(answer, sigs, backend=None, model="", mode="auto", note="", background=True, path=None, done=None):
    """Log *answer* if it is weak (or always, mode True): its signals, and
    the model's assessment unless mode is "signals" or there is no backend.
    In a background thread by default, so the user does not wait. Returns
    the thread (or None if nothing is logged)."""
    if mode in (False, None, "off", "never") or answer is None or log_path(path) is None:
        return None
    if not sigs and mode not in (True, "always", "on"):
        return None
    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    row = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "user": user, "model": model,
           "question": answer.question, "signals": sigs, "note": note,
           "seconds": round(answer.seconds or 0, 1), "lookups": len(answer.tool_calls or []),
           "context": len(answer.hits or []), "answer": (answer.text or "")[:2000]}

    def work():
        if backend is not None and mode != "signals":
            row["assessment"] = assess(backend, answer, sigs or ["(none: every answer is assessed)"], model)
        write(row, path)
        if done is not None:
            done(row)

    if not background:
        work()
        return None
    t = threading.Thread(target=work, name="ei-gap-log", daemon=True)
    t.start()
    return t


def read(path=None):
    path = log_path(path)
    out = []
    if path is None:
        return out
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


def report(rows, limit=25):
    """The gap log for a maintainer: what is missing, grouped and counted,
    then the weakest answers, newest first."""
    if not rows:
        return ("eco.ei: no weak answers logged yet. %ei logs an answer here when it found no context, "
                "its code did not fit eco, lookups found nothing, ... -- or when you flag it: %ei --flag [note]")
    missing = Counter()
    examples = {}
    for r in rows:
        for m in (r.get("assessment") or {}).get("missing", []):
            key = (m.get("kind", "other"), m.get("what", "").strip().lower())
            missing[key] += 1
            examples.setdefault(key, (m.get("why", ""), r.get("question", "")))
    quality = Counter((r.get("assessment") or {}).get("quality", "not assessed") for r in rows)
    lines = [f"eco.ei: {len(rows)} weak answer(s) logged ({log_path() or GAP_LOG}); "
             + ", ".join(f"{n} {q}" for q, n in quality.most_common())]
    if missing:
        lines.append("\nMissing, most frequent first:")
        for (kind, what), n in missing.most_common(limit):
            why, q = examples[(kind, what)]
            lines.append(f"  {n:3d}x [{kind}] {what} -- {why}")
            lines.append(f"        e.g. {q[:90]}")
    lines.append("\nNewest:")
    for r in rows[::-1][:min(limit, 10)]:
        a = r.get("assessment") or {}
        lines.append(f"- {r.get('t', '')} [{a.get('quality', 'not assessed')}] {r.get('question', '')[:90]}")
        if r.get("note"):
            lines.append(f"    flagged: {r['note']}")
        if a.get("reason"):
            lines.append(f"    why: {a['reason']}")
        if a.get("suggestion"):
            lines.append(f"    do: {a['suggestion']}")
        for s in (r.get("signals") or [])[:3]:
            lines.append(f"    signal: {s[:110]}")
    return "\n".join(lines)
