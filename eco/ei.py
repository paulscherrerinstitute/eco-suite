"""eco.ei -- ask eco. `%ei how do I do a mesh scan with two motors?`

Answers questions about using eco from what eco knows about itself and
about past beamtimes, through a language model:

  - eco's docs (docs/*.md) and its API (class/function signatures and
    docstrings, read from the source without importing it),
  - the command history of every eco console (kernel logs), each command
    marked ok / warning / failed by what followed it,
  - SciLog posts and personal notes, once indexed (`%ei --scilog`,
    `%ei --notes PATH`),
  - dated howto indexes made by another tool (config "howtos",
    `%ei --howtos on|off`): procedures with the date each section was
    written and last changed; newer ones rank first,
  - the machine's elog (elog-gfa.psi.ch: SwissFEL commissioning and
    Diagnostics by default, config "elog_logbooks"), so a question like
    "what happened to the machine since yesterday?" gets that span's
    entries in order (eco.logs_elog),
  - the running session's namespace: which devices exist and of which
    class, without initialising anything lazy,
  - escape (escape-fel), the analysis framework: its API from the
    installed package, its docs and example notebooks from an escape
    checkout (config "sources"). A question about analysis is recognised
    by its words (config "topics") and then gets mostly escape context,
    plus the primer file ~/.eco/ei_primer_escape.md if it exists.

The search part is eco.logs_ask (a local SQLite full-text index under
~/.eco). The best matches of each kind, plus the namespace listing, go to
the model as context; the model is told to answer only from them and to
cite them. Nothing an answer contains is ever executed: `%ei --paste`
puts its code at the next prompt, to read and edit first.

The model is any OpenAI-compatible endpoint. Default: PSI's ai.psi.ch,
configured in ~/.eco/ei.json (written on first use, see DEFAULT_CONFIG).
The API key is looked up in this order: $ECO_EI_API_KEY, ~/.eco/ei_api_key
(keep it mode 600), the gopass entry "ai/psi-api-key", and finally the
key VS Code's Continue extension uses for the same endpoint
(~/.continue/config.yaml). Questions, and the matching history/log
excerpts, are sent to that endpoint -- nothing else leaves the machine.

    %ei how do I set the attenuator transmission?
    %ei and only if the shutter is open?    # follow-up, same conversation
    %ei -n ...      new conversation        %ei -s ...   search only, no model
    %ei -a ...      read the question first and ask back what only you can
                    say (which axis, which ROI, ...); questions with several
                    tasks in one ("scan ... against ... and bin") are read
                    first anyway (config "ask_back": "auto"); -d answers
                    directly. Points that should be the same for everyone
                    are logged for the maintainers: %ei --guidelines
    %ei --flag ...  the last answer was not good enough (a note helps); weak
                    answers are also logged by themselves: %ei --gaps
    %ei --wish ...  a feature you are missing, recorded for the maintainers
                    with the last question (shared folder, eco.ei_shared);
                    %ei --wishes lists them
    %ei -b ...      answer in the browser   %ei -b       the last answer there
    %ei -m openai/gpt-oss-120b ...          another model (kept)
    %ei --paste     last answer's code to the next prompt
    %ei listen      ask by voice: speak, a pause ends the question; it is
                    transcribed on this machine (eco.ei_listen, needs
                    pip install "eco-suite[voice]"). `listen question.wav`
                    reads a recording (no microphone, e.g. over ssh),
                    `listen -e` puts the text at the next prompt to edit
    %ei -q QUESTION quick: one answer from the found context, without the
                    lookups the model otherwise makes while answering
                    (search, describe an object, check its code, storage;
                    eco.ei_tools, all read-only, at most "tool_calls" per
                    question). "tools": false in ~/.eco/ei.json makes -q
                    the default, and -t then asks with lookups
    Ctrl-C          while an answer is written for glow: the first shows it
                    as it comes, the second stops it (without glow: stops)
    %ei --open 2    source [2] of the last answer in its context (the
                    commands around it, the neighbouring logbook posts, ...)
    %ei --bad att   commands like `att...` that gave warnings/errors
    %ei --check-logs [DAYS | TEXT]   code in the logbooks that does not fit
                    eco today (renamed devices, removed methods); checked,
                    not run. Logbook hits with such code reach the model
                    with a warning, so it does not copy them.
    %ei --examples PATH   index notebooks (code cells) as usage examples
    %ei --index | --rebuild | --scilog [pgroup] | --notes PATH | --models | --config
    %ei --howtos [on | off]              the dated howto indexes: list, switch (saved)
    %ei --mine-howtos [elog|scilog|notes|all] [--since 2023-01-01] [--pgroup p12345]
                      [--contains WORD] [--limit 100]
                                         find howto material in the logbooks (the model
                                         reads the best candidates), then review it
    %ei --mine-review [--text]           tick what is worth keeping (again: undecided ones)
    %ei --mine-export | --mine-status    accepted ones -> a howto index %ei uses + Markdown
    %ei --elog [--rebuild]   update the elog entries now (or all again)

Every answer ends with the sources it cites, numbered, each with where to
find it: the elog entry's or SciLog logbook's address, or file:line.

SciLog (all logbooks your PSI groups can read with a personal token --
see eco.logs_scilog for getting it from the browser -- or, without one
and always on gac-bernina, what the beamline account can read):

    %ei --scilog-token                   who reads; asks for a token if none
    %ei --scilog-logbooks [--location bernina] [--pgroup p23618] [--name kern]
    %ei --scilog-index    [same filters | --all] [--rebuild]   index them (new posts only,
                                         or all again); no filter: the last choice
    %ei --scilog-search TEXT             SciLog's own search, live

Notes on paper -- photos, scanned PDFs, a webcam picture -- are transcribed
by the (vision) model once and then searched like everything else. Only
with a model connected:

    %ei --scan FILE_OR_DIR ...   images / PDFs / text files
    %ei --scan-image VAR         an image already in the session, e.g. a
                                 camera frame (numpy array) or PIL image
    %ei --webcam                 take a picture with a webcam attached to
                                 the machine eco runs on (Qt dialog)

Scanned and captured pictures are kept in ~/.eco/ei_scans (private).

From Python: `eco.ei.ask("...")`, `eco.ei.assistant()`, `.scan(paths)`,
`.scan_image(img)`.
"""
import contextlib
import datetime
import inspect
import json
import os
import queue
import re
import shlex
import stat
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from eco import ei_gaps, ei_host, ei_reading, ei_shared, logs_ask, logs_sources

CONFIG_PATH = Path.home() / ".eco" / "ei.json"
KEY_PATH = Path.home() / ".eco" / "ei_api_key"
GOPASS_KEY = "ai/psi-api-key"

DEFAULT_CONFIG = {
    "base_url": "https://ai.psi.ch/api",
    "model": "Qwen4-35B",
    # sent with every request to that model, as they are
    "model_options": {
        "Qwen4-35B": {"chat_template_kwargs": {"enable_thinking": False}},
        "Qwen3.8-27B": {"chat_template_kwargs": {"enable_thinking": False}},
        "openai/gpt-oss-120b": {"reasoning_effort": "low"},
    },
    # reads images (photos, scans, webcam) for indexing; must accept images
    "vision_model": "Qwen4-35B",
    # where scanned and captured pictures are kept (mode 700)
    "scan_dir": "~/.eco/ei_scans",
    "max_tokens": 1500,
    # share of questions (0..1) that get a small animation above the
    # spinner while %ei works (terminal only); 0: only the spinner
    "wait_animations": 1.0,
    # how an answer is shown in a terminal, as it streams: "rich" renders it
    # block by block (headings, lists, tables, highlighted code blocks);
    # "glow" styles it line by line and has glow
    # (https://github.com/charmbracelet/glow) draw it again when complete,
    # if it fits on the screen; "plain" styles it line by line. "theme":
    # "dark" or "light" terminal background ("auto": from $COLORFGBG, else
    # dark), for the code colours
    "render": "rich",
    "theme": "auto",
    # the model may look things up while it answers (eco.ei_tools: search,
    # describe, check_code, storage; all read-only), at most "tool_calls"
    # times per question; `%ei -q` answers once without lookups
    "tools": True,
    "tool_calls": 5,
    # SciLog logbooks indexed (and kept up to date) before questions until
    # `%ei --scilog-index` chooses others; null: SciLog only when chosen
    "scilog_default": {"location": "bernina"},
    # elog-gfa.psi.ch logbooks indexed (and kept up to date) before
    # questions; [] or null: none
    "elog_logbooks": ["SwissFEL commissioning", "SwissFEL Diagnostics", "Bernina"],
    # {logbook: table file} of which entry numbers belong to which
    # experiment (eco.logs_elog.read_periods); those entries get
    # "[experiment (pgroup)]" in their context. Missing files are skipped.
    "elog_experiments": {"Bernina": "~/.eco/elog_experiments_bernina.tsv"},
    "timeout": 180,
    # how many search hits of each kind go to the model
    # (recent: logbook entries of the time span a question names)
    "hits": {"command": 6, "note": 5, "elog": 3, "doc": 8, "api": 8, "example": 3, "howto": 4, "recent": 25},
    # dated howto indexes (SQLite, one row per section with when it was
    # written and last changed -- see logs_ask "dated howto indexes"),
    # made by some other tool from a shared document folder; missing files
    # are skipped. `%ei --howtos on|off` switches them (and saves that here).
    "howtos": {"enabled": True, "indexes": ["~/.eco/howto/howto_index.sqlite", "~/.eco/howto/from_logbooks.sqlite"]},
    # what is indexed besides eco itself. packages: their API, found
    # without importing them. repos: checkouts of those packages, the
    # first existing one is used; its docs/*.md and examples/**/*.ipynb
    # (plus notebooks inside the package) are indexed with the label.
    # example_dirs: more notebooks, {label: [paths]}.
    "sources": {
        "packages": ["escape"],
        "repos": {
            "escape: ": [
                "~/escape-fel",
                "~/mypy/escape-fel",
                "/sf/bernina/config/personal/lemke_h/escape-fel",
            ],
        },
        "example_dirs": {},
    },
    # a question with one of these words (or a follow-up to one) is about
    # that topic: its context comes mainly from items carrying the label
    # (docs, examples) or the module prefix (api), and the primer file is
    # added to the instructions
    "topics": {
        "escape": {
            # one of these is enough, also in an eco session
            "words": [
                "escape", "esc", "analysis", "analyse", "analyze", "analysing", "analyzing",
                "notebook", "binning", "dask", "numpy", "xarray", "array", "arrays",
                "exafs", "wavefront", "load run", "load the run", "run data", "raw data",
            ],
            # these are eco words too (a jungfrau is set up in eco): in an eco
            # session they count only two together; asked from elsewhere, one
            "weak_words": [
                "histogram", "hdf5", "h5", "jungfrau", "pump probe", "pump-probe",
                "correlation", "dataset", "datasets",
            ],
            "label": "escape: ",
            "module": "escape.",
            "primer": "~/.eco/ei_primer_escape.md",
        },
    },
    # where %ei is asked from, the side it takes when a question does not
    # say: "auto" (an eco session: eco; else a topic whose package is
    # used in the session, e.g. escape in an analysis notebook), "eco", a topic's name,
    # "none" (the best matches vote)
    "origin": "auto",
    # read a question before answering it and ask back what only the user
    # can say (eco.ei_reading): "auto" for questions with several tasks in
    # one ("scan ... against ... bin"), true for every question, false never;
    # `%ei -a` / `%ei -d` decide for one question. The reading may make up to
    # "reading_tool_calls" lookups.
    "ask_back": "auto",
    "reading_tool_calls": 3,
    # log answers that were probably weak, with the model's own assessment of
    # what was missing, for eco's maintainers (eco.ei_gaps, `%ei --gaps`):
    # "auto" assesses answers with a warning sign, true every answer,
    # "signals" logs without the extra model call, false nothing
    "gap_log": "auto",
    # previous question/answer pairs kept for follow-up questions
    "history_turns": 3,
    # rebuild the index at most this often (seconds; incremental, cheap)
    "reindex_interval": 600,
    # keep the index current in the background, so a question does not wait
    # for it: every background_interval seconds (incremental, cheap), once
    # the first index exists (it never starts the long first indexing by
    # itself). false: only a question updates it. ECO_EI_BACKGROUND=0 too.
    "background_refresh": True,
    "background_interval": 300,
    # a line typed at the prompt that is not Python but reads like a question
    # ("how do I ...", "isn't there a ...?"): "ask" offers to send it to %ei,
    # "always" sends it without asking, false shows the SyntaxError as before
    "ask_on_syntax_error": "ask",
    # the folder %ei sessions share (eco.ei_shared: the elog part of the
    # index, howto indexes, wishes); null: $ECO_EI_SHARED_DIR, else the
    # beamline configuration's "ei_shared_dir", else ei_shared.DEFAULT_SHARED_DIR
    "shared_dir": None,
}

#: the system prompt, assembled from the host(s): BASE_PROMPT with their
#: intro paragraphs and their own rules (eco.ei_host). A host's
#: system_prompt() replaces all of it.
BASE_PROMPT = """\
You are the help assistant of {systems}. Users work in an IPython session or \
a notebook and ask how to do things.

{intro}

Rules:
- Answer from the context below: docs, API signatures, examples, commands \
users actually ran (marked ok / WARNING / FAILED with what came back), \
logbook posts and notes. Prefer commands that worked. If the relevant \
commands often gave warnings or failed, say so and quote the message.
- The sources do not weigh the same. From most to least binding: the guides \
in these instructions; [doc ...] items marked "preferred"; other [doc ...] \
items; [api ...] items (what exists); [example ...] items; commands, \
logbook posts and notes (what people did once). Where they show different \
ways to do the same thing, follow the more binding one: it is the \
maintainers' convention. Use commands, posts and notes for case-specific \
detail (values, device names, pitfalls), not to choose the main method.
- [howto ...] items are operating procedures from shared documents, each \
with the date it was written and last changed (paragraphs may carry their \
own dates). Where two disagree, follow the newer one and mention the older. \
Always say the date of a howto you use; call one marked "may be outdated" \
so. For code, the docs and the API above still win over a howto.
- An item marked "legacy" shows an old way: do not propose it. If the user \
asks about it, say it is legacy and show the replacement it names.
- Logbook posts and old commands may show code from older versions. Use only \
functions, methods, keywords and components that the [api ...] items, the \
docs or the Namespace show today; where a logbook's code differs from the \
API, follow the API. Your code is checked against the source after you \
answer.
- Never invent device names, attributes, PVs or functions. Use names from the \
Namespace list and the context. If the context does not answer the question, \
say so plainly and say what to look at (e.g. `dev.get_tree()`, `help(...)`).
- Be brief: a short explanation and one runnable Python block. Cite the \
context items you used by their [tag].
- The user runs the code themselves. Warn when a suggestion moves hardware \
or starts an acquisition.
- A context item marked "!! code check" holds code that does not fit today's \
code: never copy it; say it is outdated if it is the only source.
- Say that something does not exist (an option, a sub-command, a method, a \
keyword) only when the context shows the complete list it would be in -- a \
[magic ...] item is a magic's complete help. Otherwise say you did not find \
it and how to check (`%name help`, `help(obj)`), and look it up first if you \
can.
{rules}"""


def system_prompt(host):
    """The system prompt for `host` (an eco.ei_host.Host): its own
    system_prompt() if it has one, else BASE_PROMPT with its intro and rules."""
    own = host.system_prompt()
    if own:
        return own
    rules = "".join(f"- {r.strip()}\n" for r in host.prompt_rules() if r and r.strip())
    systems = " and ".join(getattr(h, "name", "?") for h in getattr(host, "hosts", [host]))
    return BASE_PROMPT.format(systems=systems, intro=host.prompt_intro().strip() or "(no description)", rules=rules)


# -- configuration ---------------------------------------------------------------

#: knowledge packs: short guides to one area each (scans, motors, ...),
#: given to the model with the questions about it; a file of the same name
#: in USER_PACKS_DIR replaces the packaged one
PACKS_DIR = Path(__file__).resolve().parent / "ei_packs"
USER_PACKS_DIR = Path.home() / ".eco" / "ei_packs"


def load_packs(dirs=None):
    """[{"name", "title", "words", "text"}] of the knowledge packs."""
    found = {}
    for d in dirs if dirs is not None else (PACKS_DIR, USER_PACKS_DIR):
        try:
            paths = sorted(Path(d).glob("*.md"))
        except OSError:
            continue
        for path in paths:
            try:
                meta, text = ei_host.parse_front_matter(path.read_text())
            except OSError:
                continue
            words = meta.get("words") or []
            if isinstance(words, str):
                words = [words]
            found[path.stem] = {
                "name": path.stem,
                "title": meta.get("title") or path.stem,
                "words": [w.strip().strip("\"'").lower() for w in words if w.strip()],
                "text": text.strip(),
            }
    return list(found.values())



#: values ~/.eco/ei.json got as defaults when it was written; they follow
#: the current default instead of pinning the old one
FORMER_TOPICS = {
    # the escape words until 2026-12-14 ("jungfrau" alone switched an eco question to escape)
    "escape": {
        "words": [
            "escape", "esc", "analysis", "analyse", "analyze", "analysing", "analyzing",
            "notebook", "binning", "histogram", "dask", "hdf5", "h5", "jungfrau",
            "pump probe", "pump-probe", "correlation", "exafs", "wavefront",
            "load run", "load the run", "run data", "raw data", "dataset",
        ],
        "label": "escape: ",
        "module": "escape.",
        "primer": "~/.eco/ei_primer_escape.md",
    },
}

FORMER_DEFAULTS = {
    "wait_animations": (0.25, 0.4),
    # glow was the default renderer until 2026-12-14
    "render": ("auto",),
    "elog_logbooks": (["SwissFEL commissioning", "SwissFEL Diagnostics"],),
    # ai.psi.ch no longer offers it (2026-12-13)
    "model": ("Qwen3.8-27B",),
    "vision_model": ("Qwen3.8-27B",),
}


def _save_config_value(key, value, path=None):
    """Set `key` in ~/.eco/ei.json (a dict value is merged into the one there)."""
    path = Path(path or CONFIG_PATH)
    try:
        user = json.loads(path.read_text()) if path.exists() else {}
    except ValueError:
        print(f"eco.ei: {path} is not valid JSON, not saved")
        return False
    if isinstance(value, dict) and isinstance(user.get(key), dict):
        user[key].update(value)
    else:
        user[key] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(user, indent=2) + "\n")
    return True


def load_config(path=None):
    """DEFAULT_CONFIG updated by ~/.eco/ei.json (created with the defaults
    on first use, so there is a file to edit)."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    path = Path(path or CONFIG_PATH)
    if path.exists():
        try:
            user = json.loads(path.read_text())
        except ValueError as exc:
            print(f"eco.ei: ignoring {path}: {exc}")
            user = {}
        for key, value in user.items():
            if value in FORMER_DEFAULTS.get(key, ()):
                continue  # written as the default then, never chosen: today's default applies
            if key == "topics" and isinstance(value, dict):
                value = {k: v for k, v in value.items() if v != FORMER_TOPICS.get(k)}
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key].update(value)
            else:
                cfg[key] = value
    else:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(DEFAULT_CONFIG, indent=2) + "\n")
        except OSError:
            pass
    return cfg


def _continue_key(base_url):
    """apiKey of a model with this apiBase in VS Code Continue's config."""
    path = Path.home() / ".continue" / "config.yaml"
    if not path.exists():
        return None
    try:
        import yaml

        models = (yaml.safe_load(path.read_text()) or {}).get("models") or []
    except Exception:
        return None
    for m in models:
        if str(m.get("apiBase", "")).rstrip("/") == base_url.rstrip("/") and m.get("apiKey"):
            return m["apiKey"]
    return None


def _gopass_key():
    try:
        return ei_host.default_host().secret(GOPASS_KEY)
    except Exception:
        return None


def api_key(base_url=DEFAULT_CONFIG["base_url"], gopass=True):
    """(key, where it came from), or (None, None). gopass=False skips the
    gopass lookup (a subprocess, up to seconds) -- what a GUI thread may
    afford: environment and small files only."""
    key = os.environ.get("ECO_EI_API_KEY")
    if key:
        return key.strip(), "$ECO_EI_API_KEY"
    if KEY_PATH.exists():
        mode = KEY_PATH.stat().st_mode
        if mode & (stat.S_IRGRP | stat.S_IROTH):
            print(f"eco.ei: {KEY_PATH} is readable by others -- `chmod 600 {KEY_PATH}`")
        key = KEY_PATH.read_text().strip()
        if key:
            return key, str(KEY_PATH)
    key = _gopass_key() if gopass else None
    if key:
        return key.strip(), f"gopass {GOPASS_KEY}"
    key = _continue_key(base_url)
    if key:
        return key, "~/.continue/config.yaml"
    return None, None


NO_KEY_HELP = f"""eco.ei: no API key for {{base_url}}.
Get one at https://ai.psi.ch (Settings -> Account -> API keys), then either
  export ECO_EI_API_KEY=sk-...
or store it, readable only by you:
  (umask 077; echo sk-... > {KEY_PATH})
Until then %ei only searches (docs, API, history) without a model.
Then `%ei --key` to pick it up in this session."""

#: shown before the first (long) indexing when the answer will be a search
SEARCH_HELP = """eco.ei: without the model, %ei is a search, e.g.
  %ei attenuator transmission          the best matches in the docs, eco's source, the
                                       command history and the logbooks, numbered, with
                                       where each one is
  %ei --open 2                         match [2] in its context (the commands around it,
                                       the neighbouring logbook entries, the docs section)
  %ei what happened since yesterday?   the logbook entries of that time span, in order
  %ei --bad att                        commands like `att...` that gave warnings or errors
  %ei -s ...                           search only, also once there is a key"""

#: a search before the first index was built
NOT_INDEXED = "eco.ei: no search index yet -- `%ei --index` builds it whenever you like."

#: what a question without a key prints after the first time
NO_KEY_SHORT = "(search only -- no API key for the model; `%ei` says how to add one)"

#: a missing key is looked up again after this many seconds at the
#: earliest (the gopass lookup alone can take seconds)
KEY_RETRY_S = 300


NO_MODEL_FOR_SCAN = (
    "eco.ei: reading notes from pictures needs the model (an API key) -- `%ei` says how to add one."
)


#: put between a streamed answer and its corrected version
REVISED_NOTE = "\n\n---\n*Corrected after checking the code against eco:*\n\n"


class NoModel(RuntimeError):
    """Raised by Assistant.scan*/transcriber() without a connected model."""


#: seconds between progress lines of a long first read
PROGRESS_S = 10


def _every(seconds, report, template):
    """progress(*values) that reports `template` at most every `seconds`
    (and not for something done sooner)."""
    last = [time.time()]

    def progress(*values):
        if time.time() - last[0] >= seconds:
            last[0] = time.time()
            report(template.format(*values))

    return progress


def enabled():
    """False when ECO_NO_EI=1: no %ei magic, no Ask menu."""
    return os.environ.get("ECO_NO_EI", "").strip().lower() not in ("1", "true", "yes", "on")


# -- questions about a time span -------------------------------------------------

_NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
            "seven": 7, "ten": 10, "few": 3, "couple of": 2, "couple": 2}
_UNITS = {"hour": 3600, "day": 86400, "week": 7 * 86400, "month": 30 * 86400, "shift": 8 * 3600}
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_SPAN_RX = re.compile(
    r"\b(?:last|past|previous)\s+(?:(\d+|" + "|".join(_NUMBERS) + r")\s+)?(hour|day|week|month|shift)s?\b"
)
_TIME_WORDS_RX = re.compile(
    r"\b(?:(?:in|over|during|for|since|from)\s+)?(?:the\s+)?(?:(?:last|past|previous)\s+(?:\w+\s+)?"
    r"(?:hours?|days?|weeks?|months?|shifts?|night)|today|tonight|yesterday|this\s+(?:morning|week)"
    r"|recently|recent|lately|latest|or\s+so|" + "|".join(_WEEKDAYS) + r")\b",
    re.I,
)


def time_window(question, now=None):
    """(since, until) in epoch seconds for the time span a question names --
    "last day", "past 3 hours", "yesterday", "since Monday", "last night",
    "this week", "recently" -- or None. until is None for "up to now"."""
    now = time.time() if now is None else now
    q = " " + question.lower() + " "
    midnight = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    stretch = 1.5 if re.search(r"\bor so\b", q) else 1.0
    m = _SPAN_RX.search(q)
    if m:
        n = m.group(1) or "1"
        n = int(n) if n.isdigit() else _NUMBERS[n]
        return now - n * _UNITS[m.group(2)] * stretch, None
    if re.search(r"\b(last|past) night\b|\btonight\b", q):
        return midnight - 6 * 3600, None
    if re.search(r"\bsince yesterday\b", q):
        return midnight - 86400, None
    if re.search(r"\byesterday\b", q):
        return midnight - 86400, midnight
    if re.search(r"\btoday\b|\bthis morning\b", q):
        return midnight, None
    if re.search(r"\bthis week\b", q):
        return midnight - time.localtime(now).tm_wday * 86400, None
    for i, day in enumerate(_WEEKDAYS):
        if re.search(rf"\bsince {day}\b", q):
            back = (time.localtime(now).tm_wday - i) % 7
            return midnight - back * 86400, None
    if re.search(r"\b(recent|recently|lately|latest)\b", q):
        return now - 2 * 86400, None
    return None


# -- the running session ---------------------------------------------------------


def _words(text):
    """Lowercase word pieces of identifiers and module paths:
    "AttenuatorAramis" -> attenuator, aramis; "eco.xoptics.att" -> xoptics, att."""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(text))
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 1}


def _kind_of(obj):
    t = type(obj)  # not obj.__class__: that would resolve a lazy Proxy
    if t.__name__ == "Proxy":
        return "lazy"
    if hasattr(t, "set_target_value"):
        return "adjustable"
    if hasattr(t, "_append"):
        return "assembly"
    if hasattr(t, "get_current_value"):
        return "detector"
    return t.__name__


def _children(obj, limit=60):
    """`child: Class (kind)` for the components appended to an initialised
    Assembly, read from its __dict__ (no property is evaluated)."""
    out = []
    try:
        items = list(vars(obj).items())
    except TypeError:
        return out
    for name, child in items:
        if name.startswith("_") or "alias" not in getattr(child, "__dict__", {}):
            continue
        out.append(f"{name}: {type(child).__name__} ({_kind_of(child)})")
        if len(out) >= limit:
            out.append("...")
            break
    return out


class NamespaceInfo:
    """What the model is told about the session's devices. Reads only the
    Namespace's own bookkeeping; never initialises a lazy component."""

    def __init__(self, namespace):
        self.namespace = namespace

    def entries(self):
        """[(name, class name, module, state)] for every top-level name."""
        ns = self.namespace
        if ns is None:
            return []
        info = getattr(ns, "_factory_info", {}) or {}
        try:
            lazy, failed = set(ns.lazy_names), set(ns.failed_names)
            names = sorted(ns.all_names)
        except Exception:
            return []
        out = []
        for name in names:
            fi = info.get(name, {})
            factory = fi.get("obj_factory")
            cls = factory if isinstance(factory, str) else getattr(factory, "__name__", "")
            module = fi.get("module_name") or getattr(factory, "__module__", "") or ""
            state = "lazy" if name in lazy else "failed" if name in failed else ""
            out.append((name, cls, module, state))
        return out

    def expansions(self, question):
        """Namespace names whose class or module matches a word of the
        question ("attenuator" -> att), to search the history for them too."""
        qwords = {w for w in _words(question) if len(w) >= 4}
        found = []
        for name, cls, module, _state in self.entries():
            words = _words(cls) | _words(module.split(".")[-1]) | _words(name)
            if any(q.startswith(w) or w.startswith(q) for q in qwords for w in words if len(w) >= 4):
                found.append(name)
        return found[:12]

    def named(self, question):
        """[(name, class name)] of top-level names the question spells out
        ("how to see the fel energy" -> fel)."""
        tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", question))
        return [(name, cls) for name, cls, _module, _state in self.entries() if len(name) >= 3 and name in tokens]

    def text(self, question="", max_lines=400):
        entries = self.entries()
        if not entries:
            return ""
        lines = [
            f"{name}: {cls or '?'}" + (f" [{state}]" if state else "")
            for name, cls, _module, state in entries
        ]
        if len(lines) > max_lines:
            keep = set(self.expansions(question))
            lines = [ln for ln in lines if ln.split(":")[0] in keep] + [f"... {len(entries)} names in total"]
        out = ["Namespace (top-level names: class [state]):", *lines]
        # children of initialised devices the question names
        initialized = getattr(self.namespace, "initialized_items", {}) or {}
        tokens = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", question)) | set(self.expansions(question))
        for name in sorted(tokens & set(initialized))[:4]:
            children = _children(initialized[name])
            if children:
                out += [f"\nComponents of {name}:", *children]
        return "\n".join(out)


# -- the assistant -----------------------------------------------------------------


_CODE_RX = re.compile(r"```(?:python|py|ipython)?[ \t]*\n(.*?)```", re.S)


@dataclass
class Answer:
    question: str
    text: str
    hits: list = field(default_factory=list)
    model: str = ""
    seconds: float = 0.0
    #: what the code check found: [] all fine, None not checked (no code)
    problems: list = None
    #: the model rewrote its code after the check
    revised: bool = False
    #: lookups the model made while answering: [(tool, arguments, result)]
    tool_calls: list = field(default_factory=list)
    #: how the question was read before answering (eco.ei_reading.Reading), or None
    reading: object = None

    @property
    def code(self):
        """The answer's Python code blocks, joined."""
        return "\n\n".join(b.strip() for b in _CODE_RX.findall(self.text))

    @property
    def cited(self):
        """The items the answer cites by their [tag], in the order given;
        every item for a search-only answer (it lists them all)."""
        if not self.model:
            return list(self.hits)
        out = []
        for h in self.hits:
            if any(form in self.text for form in _citation_forms(h)) and all(h is not o for o in out):
                out.append(h)
        return out

    def sources(self):
        """How many items of each kind the answer was given, e.g.
        "10 commands, 6 doc, 8 api"."""
        counts = {}
        for h in self.hits:
            counts[h.kind] = counts.get(h.kind, 0) + 1
        return ", ".join(f"{n} {kind}" for kind, n in counts.items()) or "nothing found"

    def __str__(self):
        return self.text

    def __repr__(self):
        return f"<eco.ei.Answer {self.model or 'search only'}, {len(self.text)} chars, {self.sources()}: {self.question[:60]!r}>"


def _citation_forms(hit):
    """How an answer may cite a hit: its full [tag], or the shorter forms
    models write -- [doc scanning.md], [scilog 2026-05-08]."""
    tag = hit.cite()
    forms = [tag[1:-1]]
    if hit.kind in ("doc", "api", "example"):
        forms.append(hit.context)
        if hit.kind == "doc":
            forms.append(f"[doc {hit.context.split(' > ')[0]}]")
    if hit.kind in ("scilog", "note", "note_command") and hit.t:
        day = time.strftime("%Y-%m-%d", time.localtime(hit.t))
        forms.append(f"[{tag[1:].split()[0]} {day}")  # "[scilog 2026-05-08", "[note 2026-05-08"
    if hit.kind == "elog" and hit.t:
        # to the minute: the machine logbook has a dozen entries a day
        forms.append(time.strftime("[elog %Y-%m-%d %H:%M", time.localtime(hit.t)))
    return forms


class Assistant:
    """One conversation with the model about one session's namespace.
    Thread-safe enough for one question at a time from any thread (the
    desktop runs ask() on a worker)."""

    def __init__(self, namespace=None, config=None, backend=None, db_path=logs_ask.DEFAULT_DB, host=None):
        self.config = config if config is not None else load_config()
        self.host = host if host is not None else ei_host.default_host()  # what the system tells %ei about itself
        self.namespace = self.host.devices(namespace)
        self.in_session = namespace is not None  # asked from an eco session
        self.db_path = db_path
        self.history = []  # [(question, answer text)]
        self.last = None
        self.shown = None  # the last answer or listing, for --open
        self._backend = backend
        self._no_key_until = 0.0  # don't look for a missing key again before
        self._key_note_shown = False
        self._indexed_at = 0.0
        # None: not asked yet; False: the first (long) indexing was declined
        # for this session; True: go ahead
        self._index_choice = None
        self._scilog_failed = False
        self._elog_failed = False
        self._index_lock = threading.Lock()
        # the first, long read of an elog logbook runs in a thread of its own
        self._elog_lock = threading.Lock()
        self._elog_thread = None
        self.user_ns = None  # the session's names, for the code check (set by %ei)
        self._symbols = None
        self._logcheck = None

    # model ---------------------------------------------------------------

    @property
    def model(self):
        return self.config["model"]

    def set_model(self, model):
        self.config["model"] = model
        if isinstance(self._backend, logs_ask.OpenAICompatibleBackend):
            self._backend = None

    def backend(self, recheck=False, gopass=True):
        """The configured backend, or None without an API key. A missing
        key is looked for again only every KEY_RETRY_S (or with recheck).
        gopass=False: see api_key (a miss is then not remembered)."""
        if self._backend is None:
            if not recheck and time.time() < self._no_key_until:
                return None
            cfg = self.config
            key, _where = api_key(cfg["base_url"]) if gopass else api_key(cfg["base_url"], gopass=False)
            if key is None:
                if gopass:
                    self._no_key_until = time.time() + KEY_RETRY_S
                return None
            self._backend = logs_ask.OpenAICompatibleBackend(
                cfg["base_url"],
                cfg["model"],
                api_key=key,
                timeout=cfg["timeout"],
                max_tokens=cfg["max_tokens"],
                options=cfg.get("model_options", {}).get(cfg["model"], {}),
            )
        return self._backend

    def model_available(self):
        """True once a backend is set up, without looking anything up --
        for enabling GUI actions (call backend() on a worker first)."""
        return self._backend is not None

    # notes on paper ----------------------------------------------------------

    def transcriber(self):
        """A logs_sources.VisionTranscriber on the configured endpoint, or
        NoModel without a key."""
        backend = self.backend()
        if backend is None:
            raise NoModel(NO_MODEL_FOR_SCAN)
        cfg = self.config
        model = cfg.get("vision_model") or cfg["model"]
        return logs_sources.VisionTranscriber(
            cfg["base_url"], model, api_key=getattr(backend, "api_key", None),
            timeout=cfg["timeout"], options=cfg.get("model_options", {}).get(model, {}),
        )

    def scan(self, paths, report=print):
        """Transcribe (images, scanned PDFs) or read (text, PDFs with
        text) the given files or directories and add them to the index,
        dated by the dates written in them. Files already indexed and
        unchanged are skipped. Returns {"files_indexed", "items", "notes",
        "transcripts": [text per transcribed picture/page]}."""
        transcribe = self.transcriber()
        transcripts = []

        def ocr(image):
            text = transcribe(image)
            transcripts.append(text)
            if report:
                report(f"eco.ei: transcribed a picture ({len(text)} characters)")
            return text

        result = logs_ask.index_documents(paths, db_path=self.db_path, ocr=ocr)
        result["transcripts"] = transcripts
        return result

    def scan_dir(self):
        path = Path(self.config.get("scan_dir") or "~/.eco/ei_scans").expanduser()
        path.mkdir(parents=True, exist_ok=True)
        try:
            path.chmod(0o700)  # pictures of notes are private
        except OSError:
            pass
        return path

    def scan_image(self, image, label="image", report=print):
        """Keep `image` (PIL image, numpy array e.g. a camera frame, or
        image file bytes) as a PNG in the scan directory, transcribe it and
        add it to the index. Returns (path, transcript)."""
        self.transcriber()  # NoModel before anything is written
        img = logs_sources.to_pil(image)
        name = re.sub(r"[^A-Za-z0-9_-]+", "_", label)[:40] or "image"
        path = self.scan_dir() / f"{time.strftime('%Y%m%d_%H%M%S')}_{name}.png"
        img.save(path)
        result = self.scan([path], report=report)
        if str(path) in result["notes"] and not result["transcripts"]:
            raise RuntimeError(f"transcribing {path.name} failed: {result['notes'][str(path)]}")
        return path, "\n".join(result["transcripts"])

    # index ---------------------------------------------------------------

    def index_sources(self):
        """build_index() keyword arguments for eco plus the configured
        packages, repos and example dirs (those that exist)."""
        import importlib.util

        src = self.config.get("sources", {})
        topics = self.config.get("topics", {}).values()
        base = self.host.sources()
        src_dirs, doc_dirs, example_dirs = list(base["src_dirs"]), list(base["doc_dirs"]), list(base.get("example_dirs", []))
        for package in src.get("packages", []):
            try:
                spec = importlib.util.find_spec(package)  # a top-level package: not imported
            except (ImportError, ValueError):
                spec = None
            if spec is not None and spec.submodule_search_locations:
                pkg_dir = Path(list(spec.submodule_search_locations)[0])
                src_dirs.append(pkg_dir)
                # notebooks shipped inside the package, under its topic's label
                label = next((t.get("label", "") for t in topics if t.get("module") == package + "."), "")
                example_dirs.append((pkg_dir, label))
        for label, candidates in src.get("repos", {}).items():
            repo = next((Path(c).expanduser() for c in candidates if _readable_dir(Path(c).expanduser())), None)
            if repo is not None:
                doc_dirs.append((repo / "docs", label))
                example_dirs.append((repo / "examples", label))
        for label, paths in src.get("example_dirs", {}).items():
            example_dirs += [(Path(p).expanduser(), label) for p in paths]
        # a host and the config may name the same directory (escape's host
        # and config "sources"): index it once, under the first name
        return {"src_dirs": _unique_dirs(src_dirs), "doc_dirs": _unique_dirs(doc_dirs),
                "example_dirs": _unique_dirs(example_dirs)}

    #: share of the best doc/api/example matches that must belong to a
    #: topic for a question without any of its words to count as about it
    TOPIC_VOTE = 0.6

    def origin(self):
        """Where %ei is asked from, the side a question takes when it does
        not say: "eco" in an eco session, else the configured topic whose
        package the session uses (escape in an analysis notebook), else None.
        Config "origin" other than "auto" decides."""
        chosen = self.config.get("origin", "auto")
        if chosen == "none":
            return None
        if chosen and chosen != "auto":
            return chosen
        if self.in_session:
            return "eco"
        # the session's own names: `import escape`, `from escape import Array`,
        # an escape object (not sys.modules: finding the hosts imports escape)
        values = list((self.user_ns or {}).values())
        for name, t in self.config.get("topics", {}).items():
            module = (t.get("module") or "").rstrip(".")
            if module and any(_from_package(v, module) for v in values):
                return name
        return None

    def topic(self, question, follow_up=True):
        """Name of the configured topic the question (or, for a follow-up,
        the previous question) is about, or None (eco). One of the topic's
        "words" decides; its "weak_words" (also eco words) decide alone
        only when %ei is not asked from eco, else two of them together.
        Without such words the side %ei is asked from (origin()) wins; only
        where that is unknown do the best doc/api/example matches vote."""
        topics = self.config.get("topics", {})
        origin = self.origin()
        texts = [question] + ([self.history[-1][0]] if follow_up and self.history else [])
        for text in texts:
            low = " " + " ".join(re.findall(r"[a-z0-9-]+", text.lower())) + " "
            for name, t in topics.items():
                if any(f" {w.lower()} " in low for w in t.get("words", [])):
                    return name
                weak = sum(f" {w.lower()} " in low for w in t.get("weak_words", []))
                if weak >= (2 if origin == "eco" else 1):
                    return name
        if self.namespace.named(question):
            return None  # "the fel energy" is about `fel`, whatever "energy" finds
        if origin is not None:
            return origin if origin in topics else None
        try:
            hits = logs_ask.search(" ".join(texts), k=10, db_path=self.db_path, kinds=("doc", "api", "example"))
        except Exception:
            return None
        for name, t in topics.items():
            prefixes = tuple(p for p in (t.get("label"), t.get("module")) if p)
            if hits and prefixes and sum(h.context.startswith(prefixes) for h in hits) >= self.TOPIC_VOTE * len(hits):
                return name
        return None

    def origin_note(self, topic):
        """A line for the model: where the question was asked, and which
        side to take when it does not say."""
        origin = self.origin()
        if origin == "eco":
            where = "an eco session (the beamline's control system, devices in the Namespace below)"
        elif origin:
            where = f"a session with {origin} loaded and no eco session (e.g. an analysis notebook)"
        else:
            return ""
        side = topic or "eco"
        if side == origin:
            return (f"Asked from {where}. Answer for {side} unless the question clearly asks "
                    "about something else.")
        return (f"Asked from {where}, but the question is about {side}: answer for {side}, "
                f"and say how it connects to {origin} where it matters.")

    def primer(self, topic):
        path = (self.config.get("topics", {}).get(topic) or {}).get("primer")
        if not path:
            return ""
        path = Path(path).expanduser()
        try:
            return path.read_text().strip()
        except OSError:
            return ""

    def packs(self, question, follow_up=True):
        """[(title, text)] of the knowledge packs the question is about:
        at most config "packs" (default 2), most matching words first."""
        limit = int(self.config.get("packs", 2) or 0)
        if not limit:
            return []
        texts = [question] + ([self.history[-1][0]] if follow_up and self.history else [])
        low = " " + " ".join(re.findall(r"[a-z0-9_%.-]+", " ".join(texts).lower())) + " "
        scored = []
        for pack in load_packs(self.host.pack_dirs()):
            n = sum(f" {w} " in low for w in pack["words"])
            if n:
                scored.append((n, pack["title"], pack["text"]))
        scored.sort(key=lambda x: -x[0])
        return [(title, text) for _n, title, text in scored[:limit]]

    def first_index_steps(self):
        """The long first-time parts of the next refresh_index():
        [(what, rough seconds)], empty once everything is indexed."""
        from eco import logs_scilog

        exists = Path(self.db_path).exists()
        steps = [] if exists else [("docs, eco source and command history", 90)]
        try:
            filters = (logs_scilog.load_selection(self.db_path) if exists else None) or self.config.get("scilog_default")
            if filters and not self._scilog_failed and not (exists and logs_scilog.indexed_logbooks(self.db_path)):
                steps.append(("SciLog", 20))
            # the elog is not among them: it is copied from the shared folder
            # or read in the background (_refresh_elog)
        except Exception:
            pass  # an unreadable index: refresh_index reports it
        return steps

    def refresh_index(self, force=False, report=print, wait=True, interval=None):
        """Incremental logs_ask.build_index(), at most every
        reindex_interval seconds (or `interval`) unless forced. After the
        first indexing was declined (ask(confirm=...)), only what is
        indexed already is updated, until forced. wait=False: return None
        at once if another thread (the background refresh) is updating."""
        if not self._index_lock.acquire(blocking=wait):
            return None
        try:
            return self._refresh_index_locked(force, report, self.config["reindex_interval"] if interval is None else interval)
        finally:
            self._index_lock.release()

    def _refresh_index_locked(self, force, report, interval):
        if force:
            self._index_choice = True
        elif time.time() - self._indexed_at < interval:
            return None
        first_time = self._index_choice is not False
        fresh = not Path(self.db_path).exists()
        if fresh and not first_time:
            return None
        if fresh and report:
            report("eco.ei: building the search index (docs, eco source, command history) -- the first time takes a while ...")
        t0 = time.time()
        result = logs_ask.build_index(db_path=self.db_path, **self.index_sources())
        self._indexed_at = time.time()
        if report and (fresh or force):
            report(f"eco.ei: index has {result['items']} items ({result['files_indexed']} files updated, {time.time() - t0:.1f} s)")
        self._refresh_scilog(report, first_time=first_time)
        self._refresh_elog(report, first_time=first_time)
        self._symbols = self._logcheck = None  # the source may have changed: re-read changed files
        return result

    # the code check ----------------------------------------------------------

    def symbols(self):
        """eco's (and the configured packages') classes and functions, for
        the code check; cached per file."""
        from eco import ei_check

        if self._symbols is None:
            self._symbols = ei_check.build(
                ei_check.source_dirs(self.index_sources()), cache_path=Path(self.db_path).with_name(ei_check.SYMBOLS_NAME)
            )
        return self._symbols

    def check_code(self, text):
        """[ei_check.Problem] of the Python blocks in `text`; None if it has
        none (or the check is switched off: config "check_code")."""
        from eco import ei_check

        if not self.config.get("check_code", True) or not _CODE_RX.search(text):
            return None
        try:
            return ei_check.check_answer(text, self.symbols(), self.namespace.entries(), self.user_ns)
        except Exception:
            return None  # a check that fails must not cost the answer

    def _revision_request(self, problems):
        """The follow-up asking the model to correct its code, with the API
        items of the names that did not fit."""
        names = set()
        for p in problems:
            names.update(re.findall(r"[A-Za-z_]\w+", p.code)[-1:])
            names.update(re.findall(r"did you mean ([\w, .]+)\?", p.message)[:1])
        context = []
        for name in sorted(names):
            for hit in logs_ask.search(name.split(",")[0].strip(), k=3, db_path=self.db_path, kinds=("api",)):
                if hit.text not in context:
                    context.append(hit.text)
        return (
            "Your code was checked against eco's source code and the session (it was not run). "
            "These lines do not fit eco as it is today:\n"
            + "\n".join(f"- {p}" for p in problems)
            + ("\n\nThe relevant API:\n" + "\n".join(context[:12]) if context else "")
            + "\n\nWrite the answer again with code that uses only what exists. If something cannot be "
            "done with the existing API, say so instead of guessing. Keep the same format."
        )

    def rebuild_index(self, report=print):
        """The index from scratch: removed, then built again with SciLog and
        the elog (minutes). Notes added with --notes/--scan need adding again."""
        with self._index_lock:
            for suffix in ("", "-journal", "-wal", "-shm"):
                path = Path(str(self.db_path) + suffix)
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            self._scilog_failed = self._elog_failed = False
        if report:
            report(f"eco.ei: {self.db_path} removed, building it again ...")
        result = self.refresh_index(force=True, report=report)
        if report:
            report("eco.ei: done; notes added with `%ei --notes` or `--scan` need adding again")
        return result

    def _refresh_scilog(self, report, first_time=True):
        """New posts of the SciLog logbooks chosen last time (by default
        config["scilog_default"], Bernina's), and away with those of
        logbooks no longer readable. One failure report per session; the
        existing index is searched regardless."""
        from eco import logs_scilog

        filters = logs_scilog.load_selection(self.db_path) or self.config.get("scilog_default")
        if not filters:
            return
        try:
            first = not logs_scilog.indexed_logbooks(self.db_path)
            if first and not first_time:
                return
            reader = logs_scilog.reader(timeout=10)
            if first and report:
                report(f"eco.ei: indexing SciLog {filters} as {reader.identity} -- the first time reads every post, a minute or more; Ctrl-C stops it ...")
            r = logs_scilog.update(
                reader, filters, db_path=self.db_path, report=None,
                progress=_every(PROGRESS_S, report, "eco.ei: SciLog {0}/{1} logbooks read, {2} posts ...") if first and report else None,
            )
        except logs_scilog.TokenError:
            if report and not self._scilog_failed:
                report("eco.ei: SciLog is not searched: no SciLog token here (`%ei --scilog-token` tells how to add one)")
            self._scilog_failed = True
            return
        except Exception as exc:
            if report and not self._scilog_failed:
                report(f"eco.ei: SciLog not updated ({type(exc).__name__}: {str(exc).splitlines()[0]})")
            self._scilog_failed = True
            return
        if first and report:
            report(f"eco.ei: {r['new_posts']} SciLog posts from {r['logbooks']} logbooks indexed")
        self._scilog_failed = False
        if report and r["dropped"]:
            report(f"eco.ei: {r['dropped']} SciLog posts removed: {r['identity']} can no longer read their logbooks")

    def shared_dir(self):
        """The folder %ei sessions share (eco.ei_shared), or None."""
        return ei_shared.shared_dir(self.config)

    def _refresh_elog(self, report, rebuild=False, first_time=True, background=None):
        """New entries of config["elog_logbooks"] (first_time=False: only
        of those indexed already). What the shared folder has (eco.ei_shared)
        is copied first, so the elog is asked only for what came after, and
        what was read is published there for the other sessions.

        A logbook read for the first time (all its entries: a minute or
        more) is read in a thread of its own when `background` (default:
        when called for a question, i.e. with a report): the question is
        answered meanwhile from what is indexed. One failure report per
        session; the existing index is searched regardless."""
        from eco import logs_elog

        logbooks = list(self.config.get("elog_logbooks") or [])
        shared = self.shared_dir()
        imported = {}
        if shared is not None and logbooks and not rebuild:
            try:
                imported = ei_shared.import_elog(self.db_path, logbooks, shared)
            except Exception as exc:
                if report and not self._elog_failed:
                    report(f"eco.ei: the shared elog index in {shared} was not read ({type(exc).__name__}: {exc})")
            if imported and report and sum(imported.values()) > 500:
                report("eco.ei: " + ", ".join(f"{lb}: {n} entries" for lb, n in imported.items())
                       + f" copied from the shared index ({shared})")
        try:
            known = logs_elog.indexed_logbooks(self.db_path)
        except Exception:
            known = {}
        if not first_time:
            logbooks = [lb for lb in logbooks if lb in known]
        if not logbooks and not known:
            return None
        fresh = [lb for lb in logbooks if lb not in known]
        if background is None:
            background = report is not None
        if (fresh or rebuild) and background:
            if self._elog_thread is not None and self._elog_thread.is_alive():
                return None
            if report:
                report(f"eco.ei: reading the elog {', '.join(fresh or logbooks)} in the background (a minute or more); "
                       "this answer comes from what is indexed, the next ones include it")
            self._elog_thread = threading.Thread(
                target=self._update_elog, args=(logbooks, None, rebuild, shared), name="eco-ei-elog", daemon=True
            )
            self._elog_thread.start()
            return None
        return self._update_elog(logbooks, report if (fresh or rebuild) else None, rebuild, shared, failures=report)

    def _update_elog(self, logbooks, report, rebuild, shared, failures=None):
        """logs_elog.update(), then the result published to the shared folder."""
        from eco import logs_elog

        if not self._elog_lock.acquire(blocking=False):
            return None  # another thread is reading it
        try:
            periods = {lb: logs_elog.read_periods(p) for lb, p in (self.config.get("elog_experiments") or {}).items()}
            r = logs_elog.update(logbooks, db_path=self.db_path, report=report, rebuild=rebuild, periods=periods)
        except Exception as exc:
            if failures and not self._elog_failed:
                failures(f"eco.ei: elog not updated ({type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''})")
            self._elog_failed = True
            return None
        finally:
            self._elog_lock.release()
        self._elog_failed = False
        if shared is not None and r and (r["new_entries"] or rebuild):
            try:
                r["published"] = ei_shared.publish_elog(self.db_path, logbooks, shared)
            except Exception as exc:
                r["published"] = {}
                if failures:
                    failures(f"eco.ei: the elog entries were not shared ({type(exc).__name__}: {exc})")
        return r

    def howto_indexes(self):
        """The dated howto index files that are searched: [] when switched off."""
        h = self.config.get("howtos") or {}
        if not h.get("enabled", True):
            return []
        found = [str(Path(p).expanduser()) for p in h.get("indexes", []) if Path(p).expanduser().is_file()]
        names = {Path(p).name for p in found}  # a local copy of a shared one wins
        return found + [p for p in ei_shared.howto_indexes(self.shared_dir()) if Path(p).name not in names]

    def search(self, query, k=10, kinds=logs_ask.ALL_KINDS, **kw):
        """logs_ask.search over this assistant's index and its howto indexes."""
        return logs_ask.search(query, k=k, db_path=self.db_path, kinds=kinds,
                               howto_indexes=self.howto_indexes(), **kw)

    def set_howtos(self, enabled, save=True):
        """Switch the howto indexes on or off, for this session and (save)
        in ~/.eco/ei.json."""
        self.config.setdefault("howtos", {})["enabled"] = bool(enabled)
        if save:
            _save_config_value("howtos", {"enabled": bool(enabled)})

    def howtos_report(self):
        h = self.config.get("howtos") or {}
        lines = [f"eco.ei: howto indexes are {'on' if h.get('enabled', True) else 'off'}"
                 " (`%ei --howtos on|off`, saved in ~/.eco/ei.json)"]
        for p in h.get("indexes", []):
            lines.append("  " + logs_ask.howto_index_summary(Path(p).expanduser()))
        if not h.get("indexes"):
            lines.append('  none configured: "howtos": {"indexes": [...]} in ~/.eco/ei.json')
        return "\n".join(lines)

    def retrieve(self, question, follow_up=True):
        """Best hits per kind, for the question plus (for a follow-up) the
        previous question, plus namespace names its words point to."""
        query = question
        if follow_up and self.history:
            query += " " + self.history[-1][0]
        expansions = self.namespace.expansions(question)
        if expansions:
            query += " " + " ".join(expansions)
        quota = self.config["hits"]
        topic = self.topic(question, follow_up=follow_up)
        t = self.config.get("topics", {}).get(topic) or {}
        label, module = t.get("label"), t.get("module")
        # (kinds, how many, context prefix, excluded prefix)
        if topic:
            groups = [
                (("example",), 6, label, None),
                (("api",), 8, module, None),
                (("doc",), 5, label, None),
                (("api",), 2, None, module),
                (("doc",), 2, None, label),
                (("command",), 4, None, None),
                (("scilog", "note", "note_command"), 3, None, None),
            ]
        else:
            # eco questions: the topic packages' API, docs and examples
            # only through the example quota
            module_out = [t["module"] for t in self.config.get("topics", {}).values() if t.get("module")]
            groups = [
                # docs first: the documented way is what the model reads
                # first; commands and logbook posts add case-specific detail
                (("doc",), quota.get("doc", 8), None, None),
                (("howto",), quota.get("howto", 4), None, None),
                (("command",), quota.get("command", 6), None, None),
                (("scilog", "note", "note_command"), quota.get("note", 5), None, None),
                (("elog",), quota.get("elog", 3), None, None),
                (("api",), quota.get("api", 8), "eco." if module_out else None, None),
                (("example",), quota.get("example", 3), None, None),
            ]
        hits = self.magic_hits(question + (" " + self.history[-1][0] if follow_up and self.history else ""))
        hits += self.recent_hits(question) if not topic else []
        if not topic:
            # the class of each device the question names, with its components
            for _name, cls in self.namespace.named(question)[:3]:
                if cls:
                    found = logs_ask.search(cls, k=10, db_path=self.db_path, kinds=("api",), context_prefix="eco.")
                    hits += [h for h in found if h.context.endswith("." + cls) and h not in hits][:1]
        for kinds, k, prefix, exclude in groups:
            if kinds == ("howto",) and not self.howto_indexes():
                continue
            if k:
                found = self.search(query, k=k, kinds=kinds, context_prefix=prefix, exclude_prefix=exclude)
                if kinds == ("command",):
                    found.sort(key=lambda h: logs_ask._STATUS_ORDER[h.status])
                hits += [h for h in found if h not in hits]
        return hits

    def magics(self):
        """{name: help text} of the session's line/cell magics that are not
        IPython's own: what the source index cannot see, since a magic's
        help is often put together when it is registered."""
        try:
            from IPython import get_ipython

            shell = get_ipython()
            table = shell.magics_manager.magics if shell is not None else {}
        except Exception:
            return {}
        found = {}
        for kind in ("line", "cell"):
            for name, fn in table.get(kind, {}).items():
                owner = getattr(fn, "__self__", None)
                module = getattr(fn, "__module__", None) or (type(owner).__module__ if owner is not None else "")
                if not module or module.startswith("IPython") or name in found:
                    continue
                doc = inspect.getdoc(fn) or ""
                if doc:
                    found[name] = doc
        return found

    def magic_hits(self, question):
        """The help of each magic the question names: `%queue`, or the name
        itself (queue, queues) when it says "magic" or the name is not an
        everyday word of questions."""
        text = question.lower()
        words = {w.rstrip("s") for w in re.findall(r"[a-z_][a-z0-9_]*", text)}
        magic_word = "magic" in text or "%" in text
        hits = []
        for name, doc in sorted(self.magics().items()):
            low = name.lower()
            named = f"%{low}" in text or (len(low) >= 3 and low.rstrip("s") in words and (magic_word or low not in _COMMON_WORDS))
            if named:
                hits.append(logs_ask.Hit("magic", f"%{name}\n{doc}", f"%{name}", "ok", "", 0.0, "magic", 0.0))
        return hits[:3]

    def recent_hits(self, question, now=None):
        """The logbook entries (elog, SciLog) of the time span the question
        names, oldest first; [] if it names none. More than the "recent"
        quota: those with more of the question's other words, then the
        newest, entries with a text before title-only ones."""
        window = time_window(question, now=now)
        if not window:
            return []
        since, until = window
        found = logs_ask.recent(since, until, limit=1000, db_path=self.db_path)
        words = logs_ask._query_words(_TIME_WORDS_RX.sub(" ", question))
        found.sort(key=lambda h: (-logs_ask._coverage(words, h.text, h.context), "\n" not in h.text.strip(), -h.t))
        chosen = found[: self.config["hits"].get("recent", 25)]
        return sorted(chosen, key=lambda h: h.t)

    # asking --------------------------------------------------------------

    def logcheck(self):
        """An ei_logcheck.Checker for logbook and history code (None if the
        code check is off or cannot be set up)."""
        from eco import ei_check, ei_logcheck

        if not self.config.get("check_code", True):
            return None
        if self._logcheck is None:
            try:
                self._logcheck = ei_logcheck.Checker(
                    self.symbols(), self.namespace.entries() or self.host.static_devices()
                )
            except Exception:
                return None
        return self._logcheck

    def check_logs(self, days=None, contains=None, report=print):
        """[ei_logcheck.Finding] over the logbooks and notes in the index:
        code that does not fit eco today. days: only the last N days;
        contains: only findings whose code contains that text."""
        from eco import ei_check, ei_logcheck

        findings = ei_logcheck.check_index(
            self.symbols(), db_path=self.db_path,
            since=time.time() - days * 86400 if days else None,
            namespace=self.namespace.entries() or self.host.static_devices(),
            progress=_every(PROGRESS_S, report, "eco.ei: {0}/{1} logbook items checked ...") if report else None,
        )
        if contains:
            findings = [f for f in findings if contains in f.code]
        return findings

    def outdated(self, hit):
        """The code-check note for a logbook post or command whose code does
        not fit eco today, else ""."""
        from eco import ei_logcheck

        checker = self.logcheck()
        if checker is None or hit.kind not in ("command", "note_command", *ei_logcheck.LOG_KINDS):
            return ""
        try:
            if hit.kind in ("command", "note_command"):
                problems = checker.command_problems(hit.text)
            else:
                problems = [p for _code, ps in checker.problems_of(hit.text[:1200]) for p in ps]
        except Exception:
            return ""
        return f"\n    !! {ei_logcheck.annotation(problems)}" if problems else ""

    def storage_context(self, question):
        """The storage sheet's rows for a "where is ... stored" question
        (config "storage": false switches it off)."""
        if not self.config.get("storage", True):
            return ""
        try:
            return self.host.storage_context(question)
        except Exception:
            return ""

    def context_item(self, h):
        """One search hit as the model sees it."""
        if h.kind == "command":
            flag = f" -- {h.flags[:200]}" if h.flags else ""
            out = f"\n    -> {h.context[:200]}" if h.context else ""
            return f"{h.cite()} ({logs_ask._status_label(h)}{flag}) >>> {h.text[:400]}{out}{self.outdated(h)}"
        if h.kind == "note_command":
            return f"{h.cite()} (from notes, outcome unknown) >>> {h.text[:400]}{self.outdated(h)}"
        mark = _mark_label(h)
        if h.kind == "api":
            return f"{h.cite()}{mark} {h.text[:1500 if 'components: ' in h.text else 700]}"
        if h.kind == "example":
            return f"{h.cite()}\n```python\n{h.text[:1200]}\n```"
        if h.kind == "howto":
            old = logs_ask.howto_age_years(h) > logs_ask.HOWTO_OLD_YEARS
            by = f"; by {h.flags}" if h.flags else ""
            return (f"{h.cite()} (howto{by}{'; may be outdated' if old else ''})\n{h.text[:1500]}")
        if h.kind == "magic":
            return f"{h.cite()} (the magic's own help, as registered in this session: authoritative)\n{h.text[:3500]}"
        if h.kind == "doc":
            return f"{h.cite()} (documentation{mark.strip(' ()') and ', ' + mark.strip(' ()')})\n{h.text[:1200]}{self.outdated(h)}"
        return f"{h.cite()}\n{h.text[:1200]}{self.outdated(h)}"

    def messages(self, question, hits):
        context = [self.context_item(h) for h in hits]
        storage = self.storage_context(question)
        if storage:
            context.insert(0, storage)
        ns_text = self.namespace.text(question)
        user = (
            time.strftime("Now: %a %Y-%m-%d %H:%M\n\n")
            + (ns_text + "\n\n" if ns_text else "")
            + "Context:\n\n"
            + ("\n\n".join(context) if context else "(nothing found)")
            + f"\n\nQuestion: {question}"
        )
        system = system_prompt(self.host)
        topic = self.topic(question)
        note = self.origin_note(topic)
        if note:
            system += f"\n{note}\n"
        primer = self.primer(topic) if topic else ""
        if primer:
            system += f"\n{topic} primer (written by its maintainers, authoritative):\n{primer}\n"
        for title, text in self.packs(question):
            system += f"\n{title} -- eco's maintainers' guide, current and authoritative:\n{text}\n"
        msgs = [{"role": "system", "content": system}]
        for q, a in self.history[-self.config["history_turns"]:]:
            msgs += [{"role": "user", "content": q}, {"role": "assistant", "content": a}]
        msgs.append({"role": "user", "content": user})
        return msgs

    def ask(self, question, on_delta=None, stop=None, new=False, search_only=False, report=print, on_waiting=None,
            confirm=None, on_phase=None, on_revise=None, tools=None, ask_back=None, clarify=None):
        """Answer `question`. on_delta(text) receives the answer as it
        streams; on_waiting() is called just before the model is asked,
        on_phase(what) as each step starts ("updating the index", ...).
        The answer's code is checked against eco (check_code); if something
        does not fit, the model is asked once to correct it --
        on_revise(problems) then announces the corrected version (default:
        a separator through on_delta) -- and what still does not fit is
        noted at the end of the answer.
        search_only (or no API key): the search hits, no model.

        When the answer will be a search and the first, long indexing is
        due, the search syntax is reported first, and confirm(steps) --
        steps as from first_index_steps() -- decides whether to index now
        (once per session; without confirm it goes ahead).

        tools (default: config "tools"): the model may look things up while
        it answers (eco.ei_tools), at most config "tool_calls" times.

        ask_back (default: config "ask_back", "auto"): read the question
        first (eco.ei_reading) -- for "auto" only a question with several
        tasks in one. The reading's open points then go into the answer;
        clarify(reading), if given, lets the user answer the "ask" ones
        first (it sets Question.answer) and returns False to stop. Without
        clarify the defaults are used and stated in the answer."""
        question = question.strip()
        if new:
            self.history = []
        t0 = time.time()
        # the key first: without one the answer is a search, and the user may
        # rather not wait for the first indexing just to try %ei
        backend = None if search_only else self.backend()
        explained = False
        steps = self.first_index_steps() if backend is None and self._index_choice is None else []
        if steps:
            if report:
                if not search_only:
                    report(NO_KEY_HELP.format(base_url=self.config["base_url"]))
                    self._key_note_shown = explained = True
                report(SEARCH_HELP)
            if confirm is not None:
                self._index_choice = bool(confirm(steps))
                if not self._index_choice and report and Path(self.db_path).exists():
                    report("eco.ei: not indexed now -- `%ei --index` builds it whenever you like; "
                           "until then %ei searches what is indexed already.")
        if on_phase:
            on_phase("updating the index")
        try:
            # not waiting for a background refresh: the index it is updating
            # is searchable meanwhile
            self.refresh_index(report=report, wait=not Path(self.db_path).exists())
        except Exception as exc:
            if report:
                report(f"eco.ei: index update failed ({type(exc).__name__}: {exc}); searching the existing index")
        if self._index_choice is False and not Path(self.db_path).exists():
            self.shown = Answer(question, NOT_INDEXED, [], "", time.time() - t0)
            return self.shown
        if on_phase:
            on_phase("searching")
        hits = self.retrieve(question, follow_up=not search_only)
        doubted = bool(self.history) and not search_only and bool(_DOUBT_RX.search(question))
        if doubted:
            # the last answer missed something: search again on this question
            # alone, so the previous one's words do not decide what is found
            again = self.magic_hits(question + " " + self.history[-1][0] + " magic")
            for kinds in (("doc",), ("api",)):
                again += self.search(question, k=5, kinds=kinds)
            hits += [h for h in again if h not in hits]
        if stop is not None and stop.is_set():  # stopped while indexing or searching: no model
            self.shown = Answer(question, "(stopped before the model was asked)", hits, "", time.time() - t0)
            return self.shown
        if backend is None:
            if not search_only and report and not explained:
                # the full how-to once per session, then a reminder
                report(NO_KEY_SHORT if self._key_note_shown else NO_KEY_HELP.format(base_url=self.config["base_url"]))
                self._key_note_shown = True
            text = _listing(hits) or "Nothing in the docs, the eco source, the command history, logbooks or notes matches that."
            # not self.last: that stays the last model answer, for --paste
            self.shown = Answer(question, text, hits, "", time.time() - t0)
            return self.shown
        reading = None
        mode = self.config.get("ask_back", "auto") if ask_back is None else ask_back
        if ei_reading.needs_reading(question, mode, follow_up=bool(self.history)):
            if on_phase:
                on_phase("reading the question")
            reading = self.read(question, hits, backend, stop=stop, on_phase=on_phase, report=report)
            if reading is not None:
                ei_reading.log_guidelines(reading, question, model=self.model)
                hits = hits + self.piece_hits(reading, hits)
                if clarify is not None and (stop is None or not stop.is_set()):
                    if clarify(reading) is False:
                        self.shown = Answer(question, "(stopped before answering)", hits, "", time.time() - t0,
                                            reading=reading)
                        return self.shown
        if stop is not None and stop.is_set():
            self.shown = Answer(question, "(stopped before the model was asked)", hits, "", time.time() - t0)
            return self.shown
        msgs = self.messages(question, hits)
        if doubted:
            msgs[-1]["content"] += DOUBT_NOTE
        if reading is not None:
            msgs[-1]["content"] += "\n\n" + reading.note()
        if on_phase:
            on_phase(f"asking {self.model}")
        if on_waiting:
            on_waiting()
        use_tools = self.config.get("tools", True) if tools is None else tools
        calls = []
        if use_tools and hasattr(backend, "chat_round"):
            text, calls = self._answer_with_tools(backend, msgs, on_delta, stop, on_phase, report)
        else:
            text = backend.chat(msgs, on_delta=on_delta, stop=stop)
        problems, revised = self.check_code(text), False
        if problems and self.config.get("revise_code", True) and not (stop is not None and stop.is_set()):
            if on_phase:
                on_phase(f"checking the code: {len(problems)} problem(s), {self.model} corrects it")
            if on_revise:
                on_revise(problems)
            elif on_delta:
                on_delta(REVISED_NOTE)
            revision = msgs + [
                {"role": "assistant", "content": text},
                {"role": "user", "content": self._revision_request(problems)},
            ]
            text = backend.chat(revision, on_delta=on_delta, stop=stop)
            problems, revised = self.check_code(text), True
        if problems:
            note = unverified_note(problems)
            if on_delta:
                on_delta(note)
            text += note
        clarified = reading.summary() if reading is not None else ""
        previous = self.last if self.history else None
        self.history.append((question + (f"\n(clarified: {clarified})" if clarified else ""), text))
        self.last = self.shown = Answer(question, text, hits, self.model, time.time() - t0, problems, revised, calls,
                                        reading=reading)
        self._log_gaps(backend, previous)
        return self.last

    def _log_gaps(self, backend, previous=None):
        """The answer just given to the gap log if it looks weak (eco.ei_gaps),
        and the one before if this question repeats it in other words."""
        mode = self.config.get("gap_log", "auto")
        if mode in (False, None, "off", "never"):
            return
        try:
            background = self.config.get("gap_background", True)
            if previous is not None and ei_gaps.similar(previous.question, self.last.question) >= 0.5:
                ei_gaps.record(previous, ["asked again in other words: " + self.last.question[:150]],
                               backend, self.model, mode, background=background)
            budget = self.config.get("tool_calls")
            sigs = ei_gaps.signals(self.last, budget=budget)
            self.gap_thread = ei_gaps.record(self.last, sigs, backend, self.model, mode, background=background)
        except Exception:
            pass  # a log, never a reason for an answer to fail

    def flag(self, note=""):
        """Log the last answer as not good enough (`%ei --flag [note]`), with
        the model's assessment of what was missing. False without an answer."""
        if self.last is None:
            return False
        mode = self.config.get("gap_log", "auto")
        mode = "signals" if mode == "signals" else True
        ei_gaps.record(self.last, ["flagged by the user" + (f": {note}" if note else "")], self.backend(),
                       self.model, mode, note=note, background=self.config.get("gap_background", True))
        return True

    def read(self, question, hits, backend, stop=None, on_phase=None, report=None):
        """The question read before answering (eco.ei_reading.Reading), or
        None if the model gave nothing usable (then the answer comes as
        without reading). One model call with the usual context, the
        reading instructions and up to config "reading_tool_calls" lookups."""
        msgs = self.messages(question, hits)
        msgs[0]["content"] += "\n\n" + ei_reading.READING_PROMPT
        t0 = time.time()
        calls = []
        try:
            budget = int(self.config.get("reading_tool_calls", 3))
            if budget and self.config.get("tools", True) and hasattr(backend, "chat_round"):
                text, calls = self._answer_with_tools(backend, msgs, None, stop, on_phase, report, budget=budget)
            else:
                text = backend.chat(msgs, stop=stop)
        except Exception as exc:
            if report:
                report(f"eco.ei: reading the question failed ({type(exc).__name__}: {exc}); answering directly")
            return None
        reading = ei_reading.parse(text)
        if reading is None:
            return None
        reading.seconds, reading.tool_calls = time.time() - t0, calls
        return reading

    def piece_hits(self, reading, hits, per_piece=2, limit=12):
        """More context for a read question: the best docs, API and examples
        for each of its pieces -- eco's and escape's alike, so a question
        that is a scan *and* an analysis gets both (the topic of the whole
        question picks one)."""
        extra = []
        for query in reading.search_terms():
            for kinds in (("doc",), ("api",), ("example",)):
                try:
                    found = logs_ask.search(query, k=per_piece, db_path=self.db_path, kinds=kinds)
                except Exception:
                    continue
                extra += [h for h in found if h not in hits and h not in extra]
            if len(extra) >= limit:
                break
        return extra[:limit]

    def _answer_with_tools(self, backend, msgs, on_delta, stop, on_phase, report, budget=None):
        """(text, calls): rounds in which the model may call eco.ei_tools,
        until it answers or the budget is spent (then one round without
        tools). If the endpoint refuses tools, the ordinary answer."""
        from eco import ei_tools

        box = ei_tools.Toolbox(self)
        msgs = list(msgs)
        budget = int(self.config.get("tool_calls", ei_tools.MAX_CALLS) if budget is None else budget)
        while True:
            offer = box.specs() if len(box.calls) < budget else None
            try:
                text, calls = backend.chat_round(msgs, tools=offer, on_delta=on_delta, stop=stop)
            except Exception as exc:
                if box.calls or not offer:
                    raise
                if report:
                    report(f"eco.ei: lookups not possible ({type(exc).__name__}: {exc}); answering without them")
                return backend.chat(msgs, on_delta=on_delta, stop=stop), []
            if not calls or (stop is not None and stop.is_set()):
                return text, box.calls
            if text and on_delta:
                on_delta("\n\n")  # what it said before looking up stays shown
            turn = {"role": "assistant", "content": text or None, "tool_calls": [
                {"id": c["id"] or f"call_{len(box.calls) + i}", "type": "function",
                 "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}}
                for i, c in enumerate(calls)]}
            msgs.append(turn)
            for c, sent in zip(calls, turn["tool_calls"]):
                if len(box.calls) < budget:
                    if on_phase:
                        on_phase(f"looking up {c['name']} {_short_args(c['arguments'])}")
                    result = box.run(c["name"], c["arguments"])
                else:
                    result = "error: no more lookups for this question; answer with what you have"
                msgs.append({"role": "tool", "tool_call_id": sent["id"], "content": result})

    def reset(self):
        self.history = []


def _readable_dir(path):
    try:
        return path.is_dir() and os.access(path, os.R_OK | os.X_OK)
    except OSError:
        return False


def _listing(hits, links=False):
    lines = []
    for n, h in enumerate(hits, 1):
        first = h.text.splitlines()[0][:160] if h.text else ""
        bad = "" if h.ok else f"({logs_ask._status_label(h).lower()}: {h.flags[:80]}) "
        where = h.location()
        lines.append(f"[{n}] {h.cite()} {bad}{first}" + (f"\n      {_shown(where, links)}" if where else ""))
    if lines:
        lines.append("-- `%ei --open N` shows one of them in its context")
    return "\n".join(lines)


def unverified_note(problems):
    """What an answer gets appended when its code still does not fit eco."""
    lines = "\n".join(f"> - {p}" for p in problems[:8])
    return (
        "\n\n> **Not verified:** this code does not fully match eco's source as it is now:\n"
        f"{lines}\n> Check with `help(...)` or `dev.get_tree()` before running it."
    )


def source_list(ans, markdown=False, links=False):
    """The answer's cited sources, numbered as `%ei --open N` takes them,
    each with where it is; markdown=True for the desktop panel (links),
    links=True for terminal hyperlinks."""
    cited = ans.cited
    if not cited:
        return ""
    lines = []
    for n, h in enumerate(cited, 1):
        where = h.location()
        if markdown:
            url = _url(where)
            lines.append(f"{n}. {h.cite()}" + (f" -- [{where}]({url})" if url else ""))
        else:
            lines.append(f"[{n}] {h.cite()}" + (f"\n      {_shown(where, links)}" if where else ""))
    if markdown:
        return "**Sources**\n\n" + "\n".join(lines)
    return "-- sources (`%ei --open N` shows one in its context):\n" + "\n".join(lines)


def _url(where):
    """A location as a URL: SciLog's as it is, file:line as file://host/path
    (no line: file URLs have none). The host is where eco runs; a terminal
    elsewhere opens the same path locally, which at PSI is mostly the same
    file (NFS)."""
    if not where or where.startswith("http"):
        return where
    import socket
    from urllib.parse import quote

    path = re.sub(r":\d+$", "", where)
    return f"file://{socket.gethostname()}{quote(path)}"


def terminal_links():
    """Whether printed locations become clickable terminal hyperlinks
    (OSC 8: gnome-terminal and other VTE terminals, kitty, WezTerm, iTerm2,
    Windows Terminal, VS Code's terminal; others show the plain text).
    Not in a Jupyter/qtconsole kernel, nor with ECO_NO_HYPERLINKS=1."""
    import sys

    if os.environ.get("ECO_NO_HYPERLINKS") or os.environ.get("TERM", "dumb") == "dumb":
        return False
    if type(sys.stdout).__module__.startswith("ipykernel"):
        return False
    try:
        return sys.__stdout__.isatty()
    except Exception:
        return False


def _shown(where, links):
    """A location, as an OSC 8 terminal hyperlink when `links`."""
    url = _url(where) if links else ""
    return f"\x1b]8;;{url}\x1b\\{where}\x1b]8;;\x1b\\" if url else where


_assistants = {}


def assistant(namespace=None):
    """The session's Assistant for this namespace (one per namespace)."""
    key = id(namespace)
    if key not in _assistants:
        _assistants[key] = Assistant(namespace)
    return _assistants[key]


def ask(question, namespace=None, **kwargs):
    """eco.ei.ask("...") -> Answer (printing it streamed)."""
    return _print_answer(assistant(namespace), question, **kwargs)


def _print_answer(asst, question, **kwargs):
    import sys

    from eco import ei_wait

    out = sys.stdout
    # one display for the whole wait: the index update and the search come
    # before the model, and on a console they take seconds too
    terminal = ei_wait.in_terminal(out)
    waiting = []
    if terminal:
        animation = ei_wait.pick(asst.config.get("wait_animations", 1.0))
        waiting.append(ei_wait.Waiting(out, label="getting ready", animation=animation).start())
        waiting[0].hint = "Ctrl-C: stop"
    # the answer is shown as it is written, in full. In a terminal (config
    # "render"): "rich" renders it block by block (eco.ei_render); "glow"
    # styles it line by line and has glow draw it again in its place when it
    # is complete and fits on the screen; "plain" styles it line by line
    render = asst.config.get("render", "rich")
    if terminal and render == "rich":
        from eco import ei_render

        printer = ei_render.RichStreamPrinter(out, style=_terminal_style(asst.config))
    else:
        printer = ei_wait.StreamPrinter(out, style=terminal)
    glow_after = terminal and render == "glow" and glow_path() is not None
    lock = threading.Lock()  # on_delta runs in the answering thread
    stop = threading.Event()
    state = {"abandoned": False}

    def paused():
        shown = waiting[:1]  # the answering thread may take it off the screen meanwhile
        return shown[0].paused() if shown else contextlib.nullcontext()

    def on_phase(what):
        for shown in waiting[:1]:
            shown.label = what

    def report(text):
        with paused():
            if printer.started:
                printer.finish()
                printer.clean = False  # the answer can no longer be redrawn in place
            print(text)

    def on_delta(piece):
        with lock:
            if state["abandoned"]:
                return
            if waiting:
                waiting.pop().stop()
            printer.write(piece)

    def confirm(steps):
        what = ", ".join(f"{name} ~{seconds} s" for name, seconds in steps)
        with paused():
            try:
                reply = input(f"eco.ei: build the search index now ({what})? [Y/n] ")
            except EOFError:
                return False
        return reply.strip().lower() not in ("n", "no")

    questions = queue.Queue()  # the answering thread asks through the session's own thread

    def through_session(fn, arg):
        box = {"done": threading.Event(), "value": False}
        questions.put((fn, arg, box))
        box["done"].wait()
        return box["value"]

    def confirm_here(steps):
        return through_session(confirm, steps)

    def clarify(reading):
        with paused():
            return ei_reading.ask_in_terminal(reading)

    def clarify_here(reading):
        return through_session(clarify, reading)

    def on_revise(problems):
        # the corrected answer replaces the first one where it can, else follows it
        with lock:
            if not printer.erase():
                printer.write(REVISED_NOTE)

    kwargs.setdefault("on_revise", on_revise)
    if terminal and sys.stdin.isatty():
        kwargs.setdefault("confirm", confirm_here)
        kwargs.setdefault("clarify", clarify_here)
    kwargs.setdefault("report", report)
    result = {}
    # not worker.join(): Ctrl-C inside Thread.join() can leave CPython's bookkeeping saying the
    # thread has ended while it still runs; an Event's wait is safe to interrupt
    done = threading.Event()

    def work():
        try:
            result["ans"] = asst.ask(question, on_delta=on_delta, on_phase=on_phase, stop=stop, **kwargs)
        except BaseException as exc:  # handed to the session's thread
            result["exc"] = exc
        finally:
            done.set()

    # The answer is worked out in a thread and waited for in slices here, so that Ctrl-C reaches
    # this loop instead of breaking off the request.
    worker = threading.Thread(target=work, name="eco-ei-answer", daemon=True)
    worker.start()
    try:
        while not done.is_set():
            try:
                done.wait(0.1)
                while not questions.empty():
                    fn, arg, box = questions.get()
                    try:
                        box["value"] = fn(arg)
                    finally:
                        box["done"].set()
            except KeyboardInterrupt:
                stop.set()
                done.wait(3)  # a stream ends at its next piece
                if not done.is_set():  # still indexing or searching: left to finish on its own
                    with lock:
                        state["abandoned"] = True
                    while not questions.empty():
                        questions.get()[2]["done"].set()
                    print("\neco.ei: stopped")
                    return None
                break
    finally:
        with lock:  # erased before anything else is printed
            if waiting:
                waiting.pop().stop()
            printer.finish()
    if "exc" in result:
        exc = result["exc"]
        if isinstance(exc, KeyboardInterrupt):
            print("\neco.ei: interrupted")
        else:
            print(f"\neco.ei: {asst.model} at {asst.config['base_url']} failed: {type(exc).__name__}: {exc}")
        return None
    ans = result.get("ans")
    if ans is None:
        print("\neco.ei: stopped")
        return None
    if stop.is_set():
        print("\neco.ei: stopped" + (" -- the answer above is incomplete" if printer.started else ""))
        return None
    if ans.model:
        if not printer.started:  # nothing streamed (a backend without streaming)
            printer.write(ans.text)
            printer.finish()
        rendered = glow_after and printer.erase() and _render(asst.config, out, ans.text)
        checked = {None: "", True: "; code checked against eco", False: "; code NOT verified (see the note)"}[
            None if ans.problems is None else not ans.problems
        ] + (" after a correction" if ans.revised and not ans.problems else "")
        print(f"{'' if rendered else chr(10)}-- {ans.model}, {ans.seconds:.1f} s; context: {ans.sources()}{checked}")
        if ans.tool_calls:
            print("-- looked up: " + "; ".join(f"{n} {_short_args(a, 40)}" for n, a, _r in ans.tool_calls))
        if ans.reading is not None:
            print("-- " + reading_line(ans.reading))
        sources = source_list(ans, links=terminal_links())
        if sources:
            print(sources)
        if ans.code:
            print("-- `%ei --paste` puts the code at the next prompt")
        if _MISSING_RX.search(ans.text):
            print("-- missing something? `%ei --wish WHAT` records it as a feature request")
    elif ans.reading is not None:
        print(ans.text)  # stopped at the questions asked back
    else:
        print(_listing(ans.hits, links=terminal_links()) if ans.hits else ans.text)
    # nothing for IPython to echo as Out[]: the answer is already printed and
    # stays available as eco.ei.assistant(namespace).last (and through %ei --paste)
    return None


def reading_line(reading):
    """One line on how the question was read: "read first (3.1 s): 2 answered,
    3 assumed, 1 for the maintainers (%ei --guidelines)"."""
    asked = [q for q in reading.of_kind("ask") if q.answer]
    assumed = [q for q in reading.questions if not q.answer and q.kind != "guideline"]
    guide = reading.of_kind("guideline")
    parts = [f"{len(asked)} answered by you"] if asked else []
    parts += [f"{len(assumed)} assumed"] if assumed else []
    parts += [f"{len(guide)} for the maintainers (%ei --guidelines)"] if guide else []
    return f"read first ({reading.seconds:.1f} s)" + (": " + ", ".join(parts) if parts else ": nothing open")


#: where glow may be when it is not on PATH (the SwissFEL consoles)
GLOW_PLACES = ("/sf/daq/bin/glow",)


def glow_path():
    """The glow executable, or None."""
    import shutil

    return shutil.which("glow") or next((p for p in GLOW_PLACES if os.access(p, os.X_OK)), None)


def _terminal_style(config):
    """"dark" or "light": config "theme" (or the older "glow_style"), else
    from $COLORFGBG, else dark."""
    style = config.get("theme", "auto")
    if style not in ("dark", "light"):
        style = config.get("glow_style", "auto")
    if style in ("dark", "light"):
        return style
    # COLORFGBG="15;0": foreground;background, a light background is 7 or 15
    bg = os.environ.get("COLORFGBG", "").split(";")[-1]
    return "light" if bg in ("7", "15") else "dark"


def glow(text, width, config=None):
    """`text` (Markdown) rendered by glow for a terminal `width` wide, or None."""
    import subprocess

    exe = glow_path()
    if exe is None:
        return None
    env = dict(os.environ, CLICOLOR_FORCE="1")  # colours also into a pipe
    try:
        r = subprocess.run(
            [exe, "-s", _terminal_style(config or {}), "-w", str(max(40, min(width, 120))), "-"],
            input=text, capture_output=True, text=True, timeout=10, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 and r.stdout.strip() else None


def _render(config, out, text):
    """Print `text` rendered by glow; the plain text if glow fails. True if
    rendered."""
    import shutil

    rendered = glow(text, shutil.get_terminal_size().columns, config)
    out.write(rendered.rstrip("\n") + "\n" if rendered else text)
    out.flush()
    return rendered is not None


def _show_in_browser(asst):
    """The last answer (or search listing) as a page: written, opened if a
    browser can be started here, and its path printed."""
    import sys

    from eco import ei_page

    if asst.shown is None:
        print("eco.ei: nothing to show yet -- `%ei -b <question>`")
        return None
    from eco import ei_wait

    waiting = None
    if ei_wait.in_terminal(sys.stdout):
        waiting = ei_wait.Waiting(sys.stdout, label="making the page, with the SciLog posts it cites").start()
    try:
        path = ei_page.write(asst.shown, db_path=asst.db_path, report=None)
    except Exception as exc:
        if waiting:
            waiting.stop()
        print(f"eco.ei: the page failed: {type(exc).__name__}: {exc}")
        return None
    if waiting:
        waiting.stop()
    opened = ei_page.open_page(path)
    where = _shown(str(path), terminal_links())
    print(f"eco.ei: {'opened ' if opened else 'page: '}{where}")
    return path


# -- %ei -----------------------------------------------------------------------------


def _unique_dirs(entries):
    """Directories or (directory, label) pairs, each directory once (first wins)."""
    out, seen = [], set()
    for entry in entries:
        d = entry[0] if isinstance(entry, (tuple, list)) else entry
        try:
            key = str(Path(d).expanduser().resolve())
        except (OSError, RuntimeError, TypeError):
            key = str(d)
        if key not in seen:
            seen.add(key)
            out.append(entry)
    return out


def _mark_label(hit):
    """" (preferred: ...)" / " (legacy: ...)" for an item its authors marked
    (logs_ask ei: markers), "" otherwise."""
    mark, note = logs_ask.item_mark(hit)
    if mark == "preferred":
        return " (preferred: the maintainers' way to do this)"
    if mark == "legacy":
        return f" (legacy: do not propose{'; ' + note if note else ''})"
    return ""


def _from_package(value, package):
    """Whether `value` is `package`, one of its modules, or comes from it."""
    try:
        if isinstance(value, type(os)):
            name = value.__name__
        else:
            name = getattr(value, "__module__", None) or type(value).__module__
        return isinstance(name, str) and (name == package or name.startswith(package + "."))
    except Exception:
        return False


def _shell_namespace(shell):
    ns = shell.user_ns.get("namespace") if shell is not None else None
    return ns if hasattr(ns, "lazy_names") else None


def _listen_request(text):
    """(path or None, edit) if `text` is `listen [-e] [FILE]` (or --listen),
    else None. A bare "listen" is only that command when nothing else, or an
    existing file, follows: "listen to ..." stays a question."""
    first = text.split("\n")[0]
    try:
        tokens = shlex.split(first)
    except ValueError:
        return None
    if not tokens or tokens[0] not in ("listen", "--listen"):
        return None
    rest = [t for t in tokens[1:] if t not in ("-e", "--edit")]
    edit = len(rest) != len(tokens) - 1
    if len(rest) > 1 or (rest and not Path(rest[0]).expanduser().is_file()):
        return None if tokens[0] == "listen" else (rest[0] if rest else None, edit)
    return (rest[0] if rest else None, edit)


def _listen_magic(asst, shell, path, edit):
    """%ei listen: the question spoken (or in an audio file), transcribed
    locally (eco.ei_listen), then asked like a typed one."""
    from eco import ei_listen

    names = [name for name, _cls, _module, _state in asst.namespace.entries()]
    if not path:
        print("eco.ei: listening ... (speak, a pause ends the question)")
    try:
        heard = ei_listen.listen(asst.config, names, path)
    except ei_listen.ListenError as exc:
        print(exc)
        return None
    except Exception as exc:  # model download, decoding, ...
        print(f"eco.ei: speech input failed ({type(exc).__name__}: {exc})")
        return None
    print(f"eco.ei: heard: {heard}")
    if edit:
        shell.set_next_input(f"%ei {heard}")
        return None
    return ei_magic(heard)


def ei_magic(line, cell=None):
    """%ei <question> -- ask eco (see `eco.ei` for everything it can do)."""
    from IPython import get_ipython

    shell = get_ipython()
    asst = assistant(_shell_namespace(shell))
    asst.user_ns = getattr(shell, "user_ns", None)
    text = (line + ("\n" + cell if cell else "")).strip()
    if text.startswith(_MAYBE + " "):
        return _maybe_ask(asst, shell, text[len(_MAYBE):].strip())
    try:
        args = shlex.split(text.split("\n")[0]) if text.startswith("-") else []
    except ValueError:
        args = []
    opt = args[0] if args else ""
    rest = text[len(opt):].strip() if opt else text

    if not text:
        _key, where = api_key(asst.config["base_url"])
        print(_status(asst, where))
        if where is None:
            print(NO_KEY_HELP.format(base_url=asst.config["base_url"]))
        return None
    if opt in ("-h", "--help"):
        print(__doc__)
        return None
    request = _listen_request(text)
    if request is not None:
        return _listen_magic(asst, shell, *request)
    if opt in ("--scan", "--scan-image", "--webcam"):
        if asst.backend() is None:
            print(NO_MODEL_FOR_SCAN)
            return None
        try:
            if opt == "--scan":
                result = asst.scan(shlex.split(rest) or ["."])
                print(f"eco.ei: {result['files_indexed']} files indexed, {len(result['transcripts'])} pictures transcribed")
                for path, note in result["notes"].items():
                    if note != "OCR":
                        print(f"  {path}: {note}")
                for text in result["transcripts"][:3]:
                    print("---\n" + text.strip()[:600])
            elif opt == "--scan-image":
                if rest not in shell.user_ns:
                    print(f"eco.ei: no variable {rest!r} -- e.g. `img = cam.get_image()` first, then `%ei --scan-image img`")
                    return None
                path, text = asst.scan_image(shell.user_ns[rest], label=rest)
                print(f"eco.ei: {path} indexed:\n{text.strip()}")
            else:
                from eco.widgets.ei_qt import run_webcam_dialog

                run_webcam_dialog(asst)
        except Exception as exc:
            print(f"eco.ei: {opt} failed: {type(exc).__name__}: {exc}")
        return None
    if opt == "--key":
        if asst.backend(recheck=True) is None:
            print(NO_KEY_HELP.format(base_url=asst.config["base_url"]))
        else:
            print(f"eco.ei: API key found, answers come from {asst.model}")
        return None
    if opt == "--paste":
        if asst.last is None or not asst.last.code:
            print("eco.ei: the last answer has no code")
        else:
            shell.set_next_input(asst.last.code)
        return None
    if opt == "--models":
        backend = asst.backend()
        if backend is None:
            print(NO_KEY_HELP.format(base_url=asst.config["base_url"]))
            return None
        for m in backend.models():
            print(("* " if m == asst.model else "  ") + m)
        return None
    if opt == "--config":
        print(f"{CONFIG_PATH}:\n{json.dumps(asst.config, indent=2)}")
        return None
    if opt == "--howtos":
        arg = rest.strip().lower()
        if arg in ("on", "off"):
            asst.set_howtos(arg == "on")
        elif arg:
            print("eco.ei: `%ei --howtos [on | off]`")
            return None
        print(asst.howtos_report())
        return None
    if opt == "--index":
        asst.refresh_index(force=True)
        return None
    if opt == "--rebuild":
        asst.rebuild_index()
        return None
    if opt == "--scilog":
        # one pgroup's logbooks, as whoever reads SciLog here
        from eco import logs_scilog as ls

        if rest and not ls.valid_pgroup(rest):
            print(f"eco.ei: `%ei --scilog [pgroup]` takes a pgroup like p23618, not {rest!r}; "
                  "a question goes without the option")
            return None
        _scilog_magic(asst, "--scilog-index", _scilog_default(asst, rest.strip()))
        return None
    if opt == "--elog":
        r = asst._refresh_elog(print, rebuild="--rebuild" in rest, background=False)
        if r:
            print(f"eco.ei: elog read as {r['identity']}: {r['new_entries']} entries from {r['logbooks']} logbooks, {r['items']} items in the index")
        return None
    if opt == "--open":
        shown = asst.shown
        cited = shown.cited if shown else []
        try:
            hit = cited[int(rest) - 1]
        except (ValueError, IndexError):
            print(f"eco.ei: %ei --open N, N from 1 to {len(cited)} (the numbers under the last answer)" if cited else "eco.ei: no sources to open yet")
            return None
        text, where = logs_ask.item_context(hit, db_path=asst.db_path), hit.location()
        print(text.replace(where, _shown(where, terminal_links()), 1) if where else text)
        return None
    if opt == "--examples":
        # for this session; add it to "sources" in ~/.eco/ei.json to keep it
        asst.config.setdefault("sources", {}).setdefault("example_dirs", {}).setdefault("", []).append(rest)
        asst.refresh_index(force=True)
        return None
    if opt == "--notes":
        result = logs_ask.index_documents(rest, db_path=asst.db_path)
        print(f"eco.ei: {result['files_indexed']} files indexed, {result['items']} items in total")
        for path, note in result["notes"].items():
            print(f"  {path}: {note}")
        return None
    if opt.startswith("--scilog-"):
        _scilog_magic(asst, opt, rest)
        return None
    if opt.startswith("--mine-"):
        _mine_magic(asst, opt, rest)
        return None
    if opt == "--check-logs":
        days = int(rest) if rest.isdigit() else None
        findings = asst.check_logs(days=days, contains=None if days or not rest else rest)
        print(ei_logcheck_report(findings))
        return findings if shell is None else None
    if opt == "--bad":
        rows = logs_ask.command_outcomes(rest or None, db_path=asst.db_path, min_runs=2, limit=20)
        for r in rows:
            if r["warning"] + r["error"]:
                print(f"{r['warning'] + r['error']:4d}/{r['runs']:<4d} {r['command'][:90]}\n          {r['last_flag'][:110]}")
        return None
    if opt in ("-m", "--model"):
        model, _, rest = rest.partition(" ")
        asst.set_model(model)
        print(f"eco.ei: model {model}")
        if not rest.strip():
            return None
        return _print_answer(asst, rest)
    if opt in ("-n", "--new"):
        return _print_answer(asst, rest, new=True)
    if opt in ("-a", "--ask-back"):
        return _print_answer(asst, rest, ask_back=True)
    if opt in ("-d", "--direct"):
        return _print_answer(asst, rest, ask_back=False)
    if opt == "--guidelines":
        print(ei_reading.guidelines_report(ei_reading.read_guidelines()))
        return None
    if opt == "--gaps":
        print(ei_gaps.report(ei_gaps.read()))
        return None
    if opt == "--shared":
        if rest:
            path = Path(rest).expanduser()
            if not path.is_dir():
                print(f"eco.ei: {path} is not a folder")
                return None
            asst.config["shared_dir"] = str(path)
            _save_config_value("shared_dir", str(path))
        print("\n".join(ei_shared.status(asst.shared_dir())))
        return None
    if opt == "--wish":
        last = asst.last
        if not rest and last is None:
            print("eco.ei: `%ei --wish WHAT YOU WOULD LIKE` -- recorded for eco's maintainers, "
                  "together with the last question and answer")
            return None
        path = ei_shared.record_wish(asst.shared_dir(), rest, last.question if last else "",
                                     last.text if last else "", asst.model)
        print(f"eco.ei: wish recorded ({path}); `%ei --wishes` lists them. Thanks.")
        return None
    if opt == "--wishes":
        wishes = ei_shared.read_wishes(asst.shared_dir())
        if not wishes:
            print("eco.ei: no wishes recorded yet")
        for w in wishes[: int(rest) if rest.isdigit() else 20]:
            print(f"{w.get('time', '?')}  {w.get('user', '?')}: {w.get('wish') or '(no note)'}")
            if w.get("question"):
                print(f"    after: {w['question'][:110]}")
        return None
    if opt == "--flag":
        if asst.flag(rest):
            print("eco.ei: the last answer is logged as not good enough, with what was missing; "
                  "`%ei --gaps` shows the log. Thanks.")
        else:
            print("eco.ei: no answer to flag yet.")
        return None
    if opt in ("-t", "--tools"):  # the default now; kept so that old habits still work
        return _print_answer(asst, rest, tools=True)
    if opt in ("-q", "--quick", "--no-tools"):
        return _print_answer(asst, rest, tools=False)
    if opt in ("-s", "--search"):
        return _print_answer(asst, rest, search_only=True)
    if opt in ("-b", "--browser"):
        if rest:
            _print_answer(asst, rest)
        _show_in_browser(asst)
        return None
    return _print_answer(asst, text)


def _short_args(arguments, width=50):
    """A tool call's arguments for the wait line: values only, shortened."""
    try:
        values = json.loads(arguments or "{}").values()
        text = ", ".join(str(v) for v in values)
    except (ValueError, AttributeError):
        text = str(arguments)
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 3] + "..."


def ei_logcheck_report(findings):
    from eco import ei_logcheck

    return ei_logcheck.report(findings, links=terminal_links())


def _scilog_default(asst, pgroup=""):
    """--scilog's choice: that pgroup, else the last choice, else Bernina."""
    from eco import logs_scilog as ls

    if pgroup:
        return f"--pgroup {pgroup}"
    return "" if ls.load_selection(asst.db_path) else "--location bernina"


_MINE_KINDS = {"elog": ("elog",), "scilog": ("scilog",), "notes": ("note",), "all": ("elog", "scilog", "note")}


def _mine_args(rest):
    """(kinds, since, pgroup, contains, limit, text) from the option's words."""
    words = shlex.split(rest) if rest else []
    kinds, since, pgroup, contains, limit, text = _MINE_KINDS["all"], None, None, None, 100, False
    i = 0
    while i < len(words):
        w = words[i]
        nxt = words[i + 1] if i + 1 < len(words) else ""
        if w in _MINE_KINDS:
            kinds = _MINE_KINDS[w]
        elif w == "--since" and nxt:
            since = time.mktime(time.strptime(nxt[:10], "%Y-%m-%d")) if len(nxt) >= 10 else \
                time.mktime(time.strptime(nxt[:4], "%Y"))
            i += 1
        elif w == "--pgroup" and nxt:
            pgroup, i = nxt, i + 1
        elif w == "--contains" and nxt:
            contains, i = nxt, i + 1
        elif w == "--limit" and nxt.isdigit():
            limit, i = int(nxt), i + 1
        elif w == "--text":
            text = True
        else:
            raise ValueError(f"unknown: {w}")
        i += 1
    return kinds, since, pgroup, contains, limit, text


def _mine_review(cands, text=False):
    """The review UI that fits where the session runs."""
    from eco import ei_mine

    if not cands:
        print("eco.ei: nothing to review")
        return
    if not text:
        try:
            from qtpy import QtWidgets
            import threading

            if QtWidgets.QApplication.instance() is not None and threading.current_thread() is threading.main_thread():
                d = ei_mine.review_qt(cands)
                print(_mine_decided(d))
                return
        except Exception:
            pass
        try:
            from IPython import get_ipython

            if type(get_ipython()).__name__ == "ZMQInteractiveShell":
                from IPython.display import display

                display(ei_mine.review_widget(cands))
                return
        except Exception:
            pass
    d = ei_mine.review_terminal(cands, input_fn=input) if not text else ei_mine.review_terminal(
        cands, input_fn=lambda prompt: input(prompt))
    print(_mine_decided(d))


def _mine_decided(d):
    if not d:
        return "eco.ei: kept for later (`%ei --mine-review` shows them again)"
    n = sum(v[0] == "accepted" for v in d.values())
    return (f"eco.ei: {n} accepted, {len(d) - n} rejected -- `%ei --mine-export` makes the accepted ones "
            "a howto index %ei uses, and Markdown to copy into the howto documents")


def _mine_magic(asst, opt, rest):
    from eco import ei_mine

    if opt == "--mine-status":
        st = ei_mine.status()
        print("eco.ei: " + (", ".join(f"{k} {v}" for k, v in sorted(st.items())) or "nothing mined yet")
              + f"  ({ei_mine.STORE})")
        return
    if opt == "--mine-export":
        n = ei_mine.export()
        print(f"eco.ei: {n} accepted howtos -> {ei_mine.EXPORT_DB} (searched by %ei) and {ei_mine.EXPORT_MD}")
        return
    try:
        kinds, since, pgroup, contains, limit, text = _mine_args(rest)
    except ValueError as exc:
        print(f"eco.ei: {exc}; see `%ei -h`")
        return
    if opt == "--mine-review":
        _mine_review(ei_mine.pending(), text=text)
        return
    if opt != "--mine-howtos":
        print("eco.ei: --mine-howtos, --mine-review, --mine-export or --mine-status")
        return
    backend = asst.backend()
    if backend is None:
        print(NO_KEY_HELP.format(base_url=asst.config["base_url"]))
        return
    asst.refresh_index(report=print)
    cands = ei_mine.candidates(db_path=asst.db_path, kinds=kinds, since=since, pgroup=pgroup,
                               contains=contains, limit=limit)
    if not cands:
        print("eco.ei: no new candidates (all read before, or none look like a procedure); "
              "`%ei --mine-review` shows those not decided yet")
        return
    print(f"eco.ei: the model reads the {len(cands)} most procedure-like logbook items "
          f"({asst.model}); Ctrl-C stops, what is read so far is kept")
    try:
        judged, found = ei_mine.classify(backend, cands, model=asst.model)
    except KeyboardInterrupt:
        print("eco.ei: stopped")
    _mine_review(ei_mine.pending(), text=text)


def _scilog_magic(asst, opt, rest):
    """--scilog-token / -logbooks / -index / -search: SciLog read with a
    personal token, or as the beamline account (eco.logs_scilog)."""
    from eco import logs_scilog as ls

    if opt == "--scilog-token":
        value, where = ls.token()
        shared = ls._shared_account()
        if shared:
            try:
                reader = ls.reader()
                print(f"eco.ei: {shared} is a shared account, so no personal token here: SciLog is read as {reader.identity}; {len(reader.logbooks())} logbooks readable")
            except Exception as exc:
                print(f"eco.ei: {shared} reads SciLog as the beamline account, which failed: {type(exc).__name__}: {exc}")
            return
        if value is None or rest == "new":
            import getpass

            print(ls.TOKEN_STEPS + "\n  3. paste it here (it is not shown):")
            try:
                value = getpass.getpass("SciLog token: ")
            except (EOFError, KeyboardInterrupt):
                print("eco.ei: no token entered")
                return
            try:
                where = ls.save_token(value)
            except ValueError as exc:
                print(f"eco.ei: {exc}")
                return
        try:
            n = len(ls.Reader(value).logbooks())
        except ls.TokenError as exc:
            print(f"eco.ei: {exc}")
            return
        except Exception as exc:
            print(f"eco.ei: SciLog not reachable: {type(exc).__name__}: {exc}")
            return
        print(f"eco.ei: SciLog token from {where}: {ls.describe(value)}; {n} logbooks readable")
        return
    try:
        reader = ls.reader()
        if opt == "--scilog-search":
            if not rest:
                print("eco.ei: %ei --scilog-search TEXT")
                return
            names = {lb["id"]: lb["name"] for lb in reader.logbooks()}
            hits = reader.search(rest, limit=20)
            for h in hits:
                when = datetime.datetime.fromtimestamp(h["t"]).strftime("%Y-%m-%d %H:%M")
                text = " ".join(h["text"].split())
                print(f"{when}  {names.get(h['logbook'], h['logbook'])}  {h['author']}\n    {text[:220]}")
            print(f"-- {len(hits)} posts" + (" (the newest 20)" if len(hits) == 20 else ""))
            return
        filters = ls.parse_filters(rest)
        if opt == "--scilog-logbooks":
            filters.pop("all", None)
            lbs = reader.logbooks(**filters)
            for lb in lbs:
                print(f"{lb['touched'][:10]}  {lb['location']:<16} {lb['pgroup']:<7} {lb['name']}" + ("  (private)" if lb["private"] else ""))
            print(f"-- {len(lbs)} logbooks; `%ei --scilog-index` with the same filters indexes them")
            return
        if opt == "--scilog-index":
            if not {k for k in filters if k != "rebuild"}:
                last = ls.load_selection(asst.db_path)
                if not last:
                    print("eco.ei: which logbooks? e.g. `%ei --scilog-index --location bernina`, or `--all`")
                    return
                print(f"eco.ei: indexing the last choice: {last}")
                filters = {**last, **filters}
            what = "all posts again" if filters.get("rebuild") else "posts newer than the last time"
            print(f"eco.ei: reading SciLog as {reader.identity}; fetching {what} ...")
            result = ls.update(reader, filters, db_path=asst.db_path)
            ls.save_selection({k: v for k, v in filters.items() if k != "rebuild"}, asst.db_path)
            print(f"eco.ei: {result['new_posts']} new SciLog posts from {result['logbooks']} logbooks; index has {result['items']} items")
            if result["dropped"]:
                print(f"eco.ei: {result['dropped']} posts removed: their logbooks are no longer readable")
            return
        print(f"eco.ei: unknown option {opt} (--scilog-token, --scilog-logbooks, --scilog-index, --scilog-search)")
    except ls.TokenError as exc:
        print(f"eco.ei: {exc}")
    except ValueError as exc:
        print(f"eco.ei: {exc}")
    except Exception as exc:
        print(f"eco.ei: SciLog failed: {type(exc).__name__}: {exc}")


def _status(asst, key_where):
    return (
        f"eco.ei: model {asst.model} at {asst.config['base_url']}, "
        f"API key {'from ' + key_where if key_where else 'MISSING -- search only, `%ei --key` once you have one'}; "
        f"{len(asst.history)} earlier question(s) in this conversation.\n"
        "%ei <question> | -n new | -a read & ask back | -d direct | -t with lookups | -s search only | -b browser | "
        "-m MODEL | --paste | --flag [NOTE] | --wish TEXT | --wishes | --shared [PATH] | --gaps | --guidelines | --bad TEXT | --check-logs | "
        "--scan FILES | --scan-image VAR | --webcam | --key | --index | --rebuild | --scilog [pgroup] | --notes PATH | "
        "--scilog-token | --scilog-logbooks | --scilog-index | --scilog-search TEXT | "
        "--examples PATH | --models | --config | --help"
    )


#: an answer saying that what was asked for does not exist
_MISSING_RX = re.compile(
    r"\b(there is no|there's no|does not exist|doesn'?t exist|is not (available|possible|supported)|"
    r"not (yet )?(available|supported)|no such|cannot do it|can'?t do it|isn'?t possible)\b",
    re.I,
)

#: a follow-up that doubts the last answer ("isn't there ...?", "are you sure?")
_DOUBT_RX = re.compile(
    r"\b(isn'?t there|is there (really )?no|aren'?t there|doesn'?t (it|the|that|this)|don'?t (they|the)|"
    r"are you sure|i (think|thought|believe) there|you missed|didn'?t you|there should be|shouldn'?t there|"
    r"what about|i remember|missing)\b",
    re.I,
)

DOUBT_NOTE = (
    "\n\nThe user doubts your previous answer. Do not repeat it: check the context above again (the "
    "[magic ...] and [doc ...] items first) and look the thing up (search, describe '%name' for a magic) "
    "before answering. If you were wrong, say so plainly and give the right way."
)

#: magic names that are also ordinary words: such a magic's help is added
#: only when the question also says "magic" or writes %name
_COMMON_WORDS = {"time", "timeit", "run", "load", "save", "edit", "history", "list", "who", "store", "paste", "reset", "env", "set"}

_QUESTION_LINE_RX = re.compile(r"^%ei(\s.*)?$", re.S)


def _question_mark_transform(lines):
    """IPython reads a line ending in `?` as a help request for its last word
    (`%ei how to see the fel energy?` -> help on `energy`) before the magic
    runs. Turn a one-line %ei into a plain call first, so questions can end
    in a question mark."""
    if len(lines) != 1:
        return lines
    line = lines[0].rstrip("\n")
    if not line.rstrip().endswith("?") or not _QUESTION_LINE_RX.match(line):
        return lines
    return [f"get_ipython().run_line_magic('ei', {line[3:].strip()!r})\n"]


#: the option a prose line typed at the prompt is handed to %ei with
_MAYBE = "--from-prompt"

_FUNCTION_WORDS = {
    "the", "a", "an", "is", "are", "was", "how", "what", "why", "where", "which", "who", "when", "can", "could",
    "should", "would", "there", "i", "you", "we", "to", "do", "does", "doesn't", "isn't", "aren't", "don't", "it",
    "this", "that", "of", "for", "with", "not", "my", "me", "some", "any", "have", "has", "if", "in", "on", "and",
    "or", "please", "hmm", "ok", "so", "way", "possible",
}
_STARTS_ESCAPE = ("%", "!", "?", "/", ",", ";", "#")


def looks_like_prose(text, names=()):
    """True when `text`, which is not valid Python, reads like an English
    question or sentence: a few lines at most, mostly words, several of them
    the small words sentences are made of, not starting with a name the
    session knows (`mv mot 5`, `ls -l` stay what they are)."""
    import ast as _ast

    stripped = text.strip()
    if not stripped or stripped.startswith(_STARTS_ESCAPE) or stripped.count("\n") > 2:
        return False
    try:
        _ast.parse(stripped)
        return False
    except SyntaxError:
        pass
    words = re.findall(r"[A-Za-z][A-Za-z']*", stripped)
    if len(words) < 3 or words[0] in names:
        return False
    letters = sum(len(w) for w in words)
    if letters < 0.7 * len(re.sub(r"\s", "", stripped)):
        return False  # mostly symbols: code with a typo
    small = sum(1 for w in words if w.lower() in _FUNCTION_WORDS)
    return small >= 2 or (small >= 1 and stripped.endswith("?"))


def _prose_transform(lines):
    """IPython cleanup transform: a cell that is prose, not Python, goes to
    %ei (which asks first, config "ask_on_syntax_error")."""
    text = "".join(lines)
    if len(lines) > 3 or not text.strip():
        return lines
    try:
        from IPython import get_ipython

        shell = get_ipython()
        names = set(shell.user_ns) | set(shell.magics_manager.magics["line"])
        names |= {name for name, _cmd in shell.alias_manager.aliases}  # ls, cat, ...
    except Exception:
        shell, names = None, set()
    if not looks_like_prose(text, names):
        return lines
    if (load_config().get("ask_on_syntax_error", "ask") in (False, None, "off", "no")):
        return lines
    return [f"get_ipython().run_line_magic('ei', {(_MAYBE + ' ' + text.strip())!r})\n"]


def _maybe_ask(asst, shell, text):
    """A prose line from the prompt: offer it to %ei, or show the
    SyntaxError it would have given."""
    mode = asst.config.get("ask_on_syntax_error", "ask")
    go = mode in ("always", "yes")
    if not go:
        try:
            reply = input("eco: that is not Python -- ask %ei? [Y/n] ")
        except (EOFError, KeyboardInterrupt):
            reply = "n"
        go = reply.strip().lower() in ("", "y", "yes", "j", "ja")
    if go:
        return _print_answer(asst, text)
    try:
        compile(text, "<ipython-input>", "exec")
    except SyntaxError:
        if shell is not None:
            shell.showsyntaxerror()
        else:
            raise
    return None


_background = {"thread": None, "stop": None}


def stop_background_refresh():
    """Ends the background refresh thread (it also ends with the process)."""
    if _background["stop"] is not None:
        _background["stop"].set()
    _background["thread"] = None


def start_background_refresh(shell=None, delay=30.0):
    """A daemon thread that updates the index every "background_interval"
    seconds, so questions find it current. Idempotent. It waits `delay`
    seconds after the console started, does nothing until the first index
    exists (that long build asks first, at the first question), and never
    interrupts a question: a question that finds it busy searches the index
    as it is. Off with config "background_refresh": false or ECO_EI_BACKGROUND=0."""
    if os.environ.get("ECO_EI_BACKGROUND", "1") == "0":
        return None
    old = _background["thread"]
    if old is not None and old.is_alive():
        return old

    stop = threading.Event()
    _background["stop"] = stop

    def work():
        if stop.wait(delay):
            return
        failures = 0
        while not stop.is_set():
            wait = 300.0
            try:
                asst = assistant(_shell_namespace(shell))
                wait = max(30.0, float(asst.config.get("background_interval", 300)))
                if not asst.config.get("background_refresh", True):
                    return
                if Path(asst.db_path).exists() and asst._index_choice is not False:
                    asst.refresh_index(report=None, wait=False, interval=0)
                failures = 0
            except Exception:
                failures += 1  # a console must not be bothered by this: try again, less often
            if stop.wait(min(wait * (1 + failures), 3600.0)):
                return

    thread = threading.Thread(target=work, name="eco-ei-index", daemon=True)
    _background["thread"] = thread
    thread.start()
    return thread


def register_magic(shell):
    """Register %ei / %%ei on an IPython shell (idempotent). Nothing with
    ECO_NO_EI=1. Cheap: no network, no index, no key lookup until the
    first question."""
    if shell is None or not enabled():
        return
    shell.register_magic_function(ei_magic, magic_kind="line_cell", magic_name="ei")
    try:  # the host's own magics (eco: %storage, its own module; cheap until used)
        ei_host.default_host().register_magics(shell)
    except Exception:
        pass
    cleanup = getattr(shell, "input_transformers_cleanup", None)
    if cleanup is not None and _question_mark_transform not in cleanup:
        cleanup.append(_question_mark_transform)
    if cleanup is not None and _prose_transform not in cleanup:
        cleanup.append(_prose_transform)
    start_background_refresh(shell)
