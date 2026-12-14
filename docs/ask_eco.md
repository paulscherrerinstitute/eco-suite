# Asking eco: `%ei`

Plenty of what you need at the beamline has been done before: someone has
already typed the right command in a console, written a doc section or a
docstring, or left a SciLog post. `%ei` takes your question, finds the parts
of all that which match it, and has a language model answer from them. The
answer names the devices of *your* session and gives a code block to run.

```python
%ei how do I set the attenuator transmission to 10%?
```

```text
You have several attenuators in the namespace (`att`, `att_fe`, `att_usd`).
The standard way is to use the `set_transmission` method ...

    att.set_transmission(0.1)

This moves hardware ... [api AttenuatorAramis]

-- Qwen4-35B, 7.7 s; context: 10 command, 6 doc, 8 api; code checked against eco
```

Nothing in an answer is run for you. `%ei --paste` puts the answer's code at
the next prompt, where you can read and edit it first.

## Model and API key

The default is Qwen4-35B on PSI's `ai.psi.ch`, an OpenAI-compatible
service. `openai/gpt-oss-120b` is faster, but in tests it wrote longer
answers and was more inclined to guess names. The settings are in
`~/.eco/ei.json`, which is written with the defaults on first use.

You need your own API key from <https://ai.psi.ch> (Settings → Account).
eco looks for it in this order:

1. the environment variable `ECO_EI_API_KEY`;
2. the file `~/.eco/ei_api_key`, which should be readable only by you:
   `(umask 077; cat > ~/.eco/ei_api_key)`, paste the key, Enter, Ctrl-D
   (it then stays out of the shell history);
3. the beamline's secret store (gopass), where the shared beamline
   accounts have one;
4. the key the VS Code extension Continue uses for the same server
   (`~/.continue/config.yaml`).

**What leaves the machine:** your question, the matching history, docs and
log excerpts (SciLog posts and elog entries included) and the list of
namespace names go to the model server; so do pictures scanned with
`--scan`, `--scan-image` or `--webcam`. The server is PSI's own, but think
before indexing notes you would not paste into it yourself.

## Without a key

Not everyone has a key, so the model is optional. Without one, `%ei` still
searches the docs, the API and the command history and lists what matches.
It explains once how to add a key, and after that only notes "search only".

The search needs the index, and building it the first time takes a while:
about 1.5 minutes for the docs, the source and the command history on a
console, plus about 20 s for SciLog and 30 s for the machine's elog. So when
the answer will be a search and that first indexing is still to do, `%ei`
first shows how to search and asks:

```text
eco.ei: without the model, %ei is a search, e.g.
  %ei attenuator transmission          the best matches in the docs, eco's source, the
                                       command history and the logbooks, numbered, with
                                       where each one is
  %ei --open 2                         match [2] in its context (the commands around it,
                                       the neighbouring logbook entries, the docs section)
  %ei what happened since yesterday?   the logbook entries of that time span, in order
  %ei --bad att                        commands like `att...` that gave warnings or errors
  %ei -s ...                           search only, also once there is a key
eco.ei: build the search index now (docs, eco source and command history ~90 s, SciLog ~20 s,
        the elog SwissFEL commissioning, SwissFEL Diagnostics ~30 s)? [Y/n]
```

Enter builds it now, and the search syntax stays on screen while it does;
`n` skips it for this session, and `%ei --index` builds it later. Only a
terminal asks: eco desktop's Ask panel indexes without asking and switches
to **Search only** by itself. With a key nothing is asked; after adding one,
`%ei --key` picks it up without restarting.

`ECO_NO_EI=1` switches the feature off completely: no `%ei` magic and no
**Ask** menu.


```{admonition} Did you know?
:class: tip

`%ei --bad att` lists the `att...` commands that most often gave warnings
or errors, worst first, with the message they gave.
```
## Citations and `--open`

Every answer ends with the sources it cites, numbered, each with where to
find it:

```text
-- sources (`%ei --open N` shows one in its context):
[1] [api eco.xoptics.attenuator_aramis.AttenuatorAramis]
      /sf/bernina/.../eco/xoptics/attenuator_aramis.py:57
[2] [2026-10-14 09:12 console:bernina · 091204]
      /photonics/home/.../kernel_logs/20261014_091204_console_3f2a.jsonl:118
[3] [scilog 2026-10-13 10:02 someone@psi.ch [26x_example_p12345 (p12345)]]
      https://scilog.psi.ch/logbooks/.../dashboard
[4] [elog 2026-11-02 08:02 A. Name, B. Name [SwissFEL commissioning] [Problem, ...]]
      https://elog-gfa.psi.ch/SwissFEL+commissioning/12345
```

`%ei --open 2` shows that source in its context: for a command, the commands
typed before and after it in that session with what came back; for a SciLog
post, the whole post between its neighbours in the logbook; for docs and
code, the section or definition. A search-only listing (`%ei -s`) is
numbered the same way. An elog entry links to itself; SciLog has no
address for a single post, so a post links to its logbook, and its date and
author find it there. In eco desktop
the sources are links under the answer.

In a terminal the locations are clickable too (Ctrl+click in gnome-terminal):
eco prints them as terminal hyperlinks, which gnome-terminal and other VTE
terminals, kitty, WezTerm, iTerm2, Windows Terminal and VS Code's terminal
understand; other terminals show the plain text. A file opens in the
desktop's default application for it, at the start of the file (a file link
has no line). In a session opened over SSH the link opens the same path on
your own machine, which works for files on shared storage (`/sf`, home
directories). `ECO_NO_HYPERLINKS=1` prints plain text.

## What is searched

| Source | What it contributes |
|---|---|
| Command history | Every command typed in an eco console (`~/.eco/kernel_logs`), marked ok, warning or failed by what came back. The model is told to prefer commands that worked and to mention the ones that often gave warnings. |
| eco docs | These pages, one item per section. |
| eco API | Class and function signatures with the first paragraph of their docstrings, read from the source. Nothing is imported for this. |
| Your namespace | Which top-level devices exist and their classes, plus the components of an initialized device the question names. Lazy devices are listed without being initialized. |
| escape | The API of the installed escape package, and the docs and example notebooks of an escape checkout, plus escape's own guides for the model. escape describes this itself (its "host", see {doc}`ei_hosts`). |
| Notebooks | Code cells of more notebooks, after `%ei --examples PATH`. |
| SciLog | Bernina's logbooks by default, or those chosen with `%ei --scilog-index ...`, as far as the account can read them. |
| Machine elog | SwissFEL commissioning and SwissFEL Diagnostics on elog-gfa.psi.ch: operation, shift handovers, problems. |
| Notes | After `%ei --notes PATH` or `%ei --scan ...` has indexed them. |
| Howtos | Operating procedures from a shared document folder, each section with the date it was written and last changed, from a separate dated index (below). Off with `%ei --howtos off`. |

The search index lives in `~/.eco/history_index.sqlite`. Once it exists, a
background thread of the session updates it every five minutes, so a
question does not wait for it; a question asked while an update runs
searches the index as it is. Only files that changed are read again. The
background thread never starts the long first indexing: that waits for
your first question and asks first. `"background_refresh": false` in
`~/.eco/ei.json` (or `ECO_EI_BACKGROUND=0`) leaves updating to the
questions, at most every ten minutes as before. `%ei --rebuild` removes it and builds it again from scratch,
with SciLog and the elog (a few minutes); notes added with `--notes` or
`--scan` then need adding again, and so does a SciLog choice made with
`--scilog-index` (it falls back to Bernina's logbooks).

Where `~/.eco` is on a network share mounted by the desktop or over SMB, as
on gac-bernina, the index goes to `~/.cache/eco` instead, or to a per-user
directory in `/tmp` if that is on a share too. The database cannot be used
reliably on such a share: it fails with "unable to open database file". An
index already on the share is copied over the first time. `$ECO_INDEX_DIR`
sets the directory explicitly.

## Dated howtos

Procedures for the hardware (how to restart a server, fill a dewar, take a
pedestal) often live in shared documents rather than in eco's docs, and
many of them were written years ago. `%ei` can read such documents from a
**dated howto index**: a separate SQLite file with one row per section,
made by another tool that went through the documents' revision history.
Each section carries the date it was first written and the date it last
changed; a paragraph inside it can carry its own dates.

What changes in the answers:

- **Newer comes first.** A section that matches as well as another but is
  older ranks lower (a section three years old counts half as much as a
  new one). Text copied unchanged into two documents shows up once.
- **The dates are shown.** The citation reads
  `[howto Document > Section, written 2019-02-25, last changed 2024-11-04]`,
  and `%ei --open N` opens the document at that section. Paragraphs of a
  section that were written at different times are prefixed with their
  own dates, so an edit from last month stands out in a section from 2019.
- **The model weighs them.** It is told to follow the newer of two howtos
  that disagree and mention the older one, to say the date of every howto
  it uses, and to call a howto older than three years "may be outdated".
  For code, eco's docs and API still win over a howto.

Switch it with `%ei --howtos on` / `%ei --howtos off`; that is saved in
`~/.eco/ei.json`. `%ei --howtos` alone lists the indexes and what is in
them. The files are set in `~/.eco/ei.json`:

```json
"howtos": {"enabled": true, "indexes": ["~/.eco/howto/howto_index.sqlite"]}
```

Files that are not there are skipped, so the default costs nothing where
no index exists. `"hits": {"howto": 4}` sets how many sections go to the
model.

### The index format

Any tool can write the index; `%ei` only reads it. Dates are ISO 8601
strings. Required:

| Table | Columns |
|---|---|
| `sections` | `id` (integer key), `title` (the document), `heading_path` (`"Part > Section"`), `link` (the document's address, at the heading if possible), `text`, `written`, `last_changed`, `authors` |
| `sections_fts` | FTS5 table with `title`, `heading_path`, `text`; `rowid` = `sections.id` |

Optional, for dates inside a section: `blocks(section_id, ord, text,
written, last_changed)`, one row per paragraph, list item or table row, in
order. Other tables and columns are ignored.

One way to fill it from a shared Google Drive folder: export every
revision of every document, compare each with the one before block by
block, and give each block the date it first appeared and the dates of the
revisions that changed it. Dates are only as fine as the saved revisions,
and a document that was split off from another one starts its own history
at the split unless its text is found in the older document.

## Finding howtos in the logbooks: `%ei --mine-howtos`

A lot of what people know about operating the instrument was written once
into an elog entry or a SciLog post -- how a server was brought back, the
trick that fixed an alignment, what not to forget -- and never made it into
a howto. `%ei --mine-howtos` finds such entries, has the model draft a howto
from each, and lets you tick what is really worth keeping:

```python
%ei --mine-howtos elog --since 2020 --limit 50     # the 50 most procedure-like elog entries
%ei --mine-howtos scilog --pgroup p12345           # one beamtime's SciLog posts
%ei --mine-howtos all --contains robot             # everything indexed that mentions the robot
```

1. **Candidates, without the model.** Every indexed logbook item (elog,
   SciLog, notes) gets a score for reading like a procedure: how-to words,
   restart / recover / fix, numbered steps, commands, "make sure", "don't
   forget". Run lists and short status lines score low. The best ones, up
   to `--limit` (default 100), go on; items read before are skipped.
2. **The model reads them** in batches of five and says for each whether it
   holds a reusable procedure, how sure it is, a title ("How to ..."), the
   topic and a draft in short steps, using only what the entry says. That
   is the configured model, by default the one on ai.psi.ch. Ctrl-C stops;
   every verdict is stored as it comes, so nothing is read twice.
3. **You review.** Where the session runs decides how:

   | Where | Review |
   |---|---|
   | eco desktop, or any session with Qt | A dialog: a checkable list, the selected draft (editable) and its logbook entry with a link. |
   | Jupyter (Lab, Notebook, Voila) | One checkbox, the editable draft and the entry per candidate, **Save** and **Keep all for later**. |
   | Terminal | The drafts printed, then a checkbox list; `--text` asks for numbers instead (`1,3-5`, `none`). |

   Ticked ones are accepted (with your edits), the rest rejected; cancelling
   keeps them all for later. Drafts the model was at least 70 % sure of
   start ticked.
4. **`%ei --mine-export`** turns the accepted ones into a dated howto index
   (`~/.eco/howto/from_logbooks.sqlite`, see [Dated howtos](#dated-howtos)),
   each dated with its post's date and citing the post, so `%ei` uses them in
   answers right away, and into `~/.eco/howto/from_logbooks.md`, grouped by
   topic, to copy into the shared howto documents.

`%ei --mine-review` shows what is still undecided (and what was kept for
later); `%ei --mine-status` counts what has been read, accepted, rejected
and kept. Everything stays in `~/.eco/howto/` (`mining.sqlite` holds the
verdicts and decisions); nothing is written to a logbook or a shared
document.

## Analysis questions: escape

Data analysis is done with escape, not with eco devices. `%ei` recognizes an
analysis question by its words: one of "escape", "analysis", "binning",
"Array", "numpy", "dask", "load run", ... is enough anywhere. Words that
belong to eco as well ("jungfrau", "histogram", "hdf5", "pump-probe",
"correlation", "dataset") count alone only outside an eco session; in one,
it takes two of them ("a histogram of the jungfrau images"), so "how do I
set up the jungfrau for a scan?" stays an eco question.

A question without such words takes the side it is asked from: eco in an eco
session, escape in a notebook that uses escape (`import escape`, or escape
objects among its names) and has no eco session. The model is told where it
was asked, too. Only where neither is the case do the best matches decide
(escape if most of them come from escape). `"origin"` in `~/.eco/ei.json`
fixes the side: `"eco"`, `"escape"`, or `"none"` to always let the matches
decide; the default is `"auto"`.

The context then comes mainly from escape's API, docs and example notebooks:

```python
%ei how do I load a run and bin a detector by the delay?
```

escape tells `%ei` about itself: its docs, code, example notebooks, a
paragraph for the model's instructions, and two guides of its own, for
analysing a recorded run (loading, normalising, filtering, binning) and for
live streams (live binning, 2-D maps). They live in escape
(`escape/ei_host.py`, `escape/ei_packs/`) and come with an escape that has
them; an older escape is still searched as before.

The answer is only as good as escape's docs and examples: the model copies
their style, and their mistakes. Where they disagree with a guide, the guide
wins. A short primer in `~/.eco/ei_primer_escape.md` (core objects and
idioms, written by someone who knows escape) is added to the model's
instructions for every escape question, for your account only.

Where the escape docs and examples are read from is set under `"sources"` in
`~/.eco/ei.json`. The first existing checkout from the list is used; a
directory escape's host names as well is read only once.

## Notes on paper: photos, scans, webcam

Shift notes, notebook pages and whiteboards can be added to what `%ei`
searches. The model reads each picture once (handwriting included), and the
text is stored in the index, dated by the date written on the note and with
its command lines picked out. After that the note is found like everything
else, also without a key. This needs a model connected, so it is only
offered when there is one.

```python
%ei --scan ~/photos/shift_2026-10-14/      # pictures, PDFs (also scanned), text files
img = cam_north.get_image()                # any image in the session: a camera frame, a PIL image
%ei --scan-image img
%ei --webcam                               # take pictures with a webcam
```

In eco desktop: **Ask → Add Notes from Pictures/PDFs...** and **Add Notes
from Webcam...**, or **Scan...** and **Webcam...** in the Ask panel.

The webcam is the one attached to the computer eco runs on. In a session
opened over SSH, that is the console, not your laptop. To add a note from
your own computer, take a photo and scan the file instead. Pictures are
kept in `~/.eco/ei_scans`, readable only by you, and they are sent to the
model server to be read. A hand-drawn plot is described (axes, units, marked
values), but its data points are not read off.

## SciLog

`%ei` reads SciLog as one of two accounts:

- **as yourself**, with a personal token: every logbook your PSI groups can
  read, across pgroups and beamlines;
- **as the beamline account**, when there is no personal token, and
  always on the shared gac-bernina account. This needs no token: it logs in
  the way eco's SciLog client already does on the beamline accounts.

Either way, `%ei` reads only what that account can read *now*. Every update
lists the readable logbooks again and removes indexed posts of logbooks the
account has lost access to.

SciLog is searched by default: before a question (at most every ten
minutes) `%ei` fetches the new posts of Bernina's logbooks -- the first
time all of them, about 20 s -- or of the logbooks last chosen with
`%ei --scilog-index`. Without a token and without the beamline password it
says so once per session and searches the rest. `"scilog_default": null`
in `~/.eco/ei.json` switches the default off.

Personal accounts log in through the browser only, so `%ei` uses the token
SciLog gives the browser after that login:

1. log in at <https://scilog.psi.ch>;
2. in the browser's developer console (F12): `copy(localStorage.id_token)`;
3. in eco: `%ei --scilog-token`, and paste it at the prompt. It is not shown,
   not stored in the command history, and kept in `~/.eco/scilog_token`,
   readable only by you. `$ECO_SCILOG_TOKEN` works too.

The token lasts about two weeks; then `%ei --scilog-token new` with a fresh
one. Only ever on your own account: under a shared account (gac-bernina)
everyone using it would read SciLog as you, so eco refuses to store one
there.

```python
%ei --scilog-token                            # who reads SciLog here
%ei --scilog-logbooks --location bernina      # what that account can read there
%ei --scilog-index --location bernina         # all of it, ~20 s for 40 000 posts
%ei --scilog-index                            # later: only what is new, < 1 s
%ei --scilog-search tapedrive trigger         # SciLog's own search, live
%ei what trigger settings did we use for the tapedrive?
```

Indexed posts are kept in the local index, so searching them needs no
network, and an expired token loses nothing already indexed. An update
fetches only posts newer than the last one, so a post edited or deleted
later keeps its indexed version until `%ei --scilog-index --rebuild` reads
the chosen logbooks again completely (~20 s for Bernina's).

Indexed posts are searched together with the history and the docs; the
ones that match a question go to the model with it, like every other
excerpt.

## The machine's elog

The accelerator is still logged in the classic elog at
<https://elog-gfa.psi.ch>, and `%ei` searches its SwissFEL commissioning
and SwissFEL Diagnostics logbooks along with everything else, plus the
Bernina logbook, where the beamtimes were logged before SciLog. The
machine's logbooks are most useful for what happened to the machine lately:

```python
%ei what happened to the machine over the last day or so?
%ei any Athos problems since Friday?
%ei what did the operators change last night?
```

A question that names a time span -- "last day", "past 3 hours",
"yesterday", "since Monday", "last night", "this week", "recently" -- gets
the logbook entries of that span (elog and SciLog, up to 25, those with
more of the question's other words first) in time order, and the model is
told the current time. The answer goes through them in order, citing each
entry, and the sources link to the entries themselves.

The first time, each logbook is read completely (SwissFEL commissioning
and Bernina are ~42 000 entries each, a minute or more). That runs in the
background: the question that started it is answered from what is indexed
already, and the next ones include the elog. With a shared folder (below)
there is nothing to read the first time: the entries are copied from there
in a few seconds. After that, each update (at most every ten minutes,
before a question, and in the background) fetches only the days since the
last one, in about a second.
An entry edited more than a day after it was written keeps its indexed
version until `%ei --elog --rebuild`. Which logbooks are read is set by
`"elog_logbooks"` in `~/.eco/ei.json` (logbook names as on the elog's
tabs, `[]` for none).

### Shared between sessions: the shared folder

Every account keeps its own index (command history and SciLog read as
yourself are not everyone's), on a local disk: SQLite does not work on
network shares like gac-bernina's `~/.eco`. What is the same for everyone
and slow to make goes into one shared folder instead:

| in the folder | what |
|---|---|
| `index/elog.sqlite` | the elog entries: a new session copies them instead of reading the elog |
| `howto/*.sqlite` | dated howto indexes, searched by every session (a local one of the same name wins) |
| `wishes/*.json` | `%ei --wish` requests, one file each |

Every account uses `/sf/bernina/code/gac-bernina/expi` unless something
else is set: `%ei --shared PATH` (saved as `"shared_dir"` in
`~/.eco/ei.json`), `$ECO_EI_SHARED_DIR` (`off` for none), or
`"ei_shared_dir"` in the beamline configuration (`config_bernina`). Where
the folder does not exist, nothing is shared. `%ei --shared` shows what the folder holds and whether this account
may update it.

A session that reads new elog entries publishes them back: it updates a
copy on its own disk and swaps the shared file for it (`os.replace`, under
a lock directory `index/elog.lock`). The shared file is never changed in
place, and readers open it read-only, so several accounts and consoles can
use it at the same time. Publishing needs write access to the folder only,
not to the file another account wrote; an account that can only read the
folder still gets the entries and just does not publish.

### Which experiment an entry belongs to

For a time, one logbook held the beamtimes of several experiments one after
another, and nothing in an entry says which experiment it belongs to. A
table of entry numbers fixes that: every entry inside an experiment's range
gets `[<experiment> (<pgroup>)]` in its context, the same form SciLog posts
carry. A question naming the pgroup or the experiment then finds that
beamtime's elog entries, and the citation says which beamtime an entry is
from:

```text
# pgroup <TAB> experiment <TAB> first-last entry number
p12345	20x_example	269-2132
p12346	20y_example	2133-
p12347	20z_example
```

`2133-` runs until the next experiment's first entry; a line without
numbers is skipped. The table is a private file named per logbook in
`~/.eco/ei.json`; a missing file changes nothing:

```json
"elog_experiments": {"Bernina": "~/.eco/elog_experiments_bernina.tsv"}
```

After an edit to the table, the next update re-tags the entries already
indexed, without reading the logbook again.

The default logbooks can be read without logging in. A logbook that asks for a
login is read as the beamline account, the way eco's elog client already
logs in on the beamline accounts.

elog-gfa.psi.ch sends its certificate without the intermediate one, which
browsers fetch by themselves and Python does not. eco does the same as the
browsers: it downloads the intermediate certificate from the address the
server's certificate gives, keeps it only if a root that certifi trusts
signed it, and stores the completed bundle in `~/.eco/ca/`. Certificate
checking stays on.

## The code is checked against eco

Logbook posts and old commands show code from older versions of eco, and
the model sometimes takes it over. So every answer's code is read against
eco as it is now, without running anything:

- every attribute: does `mono.theta` have `home`? Does `mono` have
  `thetaa`?
- every keyword: does `scans.ascan` take `Npulses=`?
- every `import` from eco, and whether the code is Python at all;
- in a session, whether a device name exists.

Objects the session has already built are looked at directly (without
evaluating any property). Everything else is looked up in eco's source:
each class's methods and their parameters, its attributes, the components
it `_append`s with their classes. A lazy device is never built for this.
Where eco builds something at run time, such as components named in a
loop, nothing is claimed.

If something does not fit, the model gets the list, with the real API of
the names involved, and corrects its answer once; the corrected answer
follows the first one, marked as such. What still does not fit is listed at the
end of the answer under **Not verified**. The last line says
`code checked against eco` when everything fits. `"check_code": false` in
`~/.eco/ei.json` switches the check off; `"revise_code": false` keeps the
note but skips the correction.

```{admonition} Did you know?
:class: tip

The check knows what class decorators add: `mv`, `umv` and `wm` on a
motor come from `spec_convenience`, not from the class itself, and are
still recognised.
```

### Code in the logbooks

The same check runs over the logbooks. Any logbook post or command that
`%ei` gives the model and that uses a name eco no longer has reaches the
model with a warning not to copy it. `%ei --check-logs` lists all of them
at once:

```python
%ei --check-logs          # everything indexed
%ei --check-logs 90       # posts of the last 90 days
%ei --check-logs las      # only code containing "las"
```

```text
eco.ei: 129 kinds of outdated or wrong code in 1199 logbook lines (checked against eco's source, not run):

  `las.pulse_energy_pump` -- LaserBernina has no pulse_energy_pump  (284x, last 2024-05-25)
      newest: [scilog 2024-05-25 22:57 beamline@psi.ch [24x_example_p12345 (p12345)]]
  `mono.mono_und_energy_time_corrected.energy_delay_c` -- MonoTimecompensation has no energy_delay_c (did you mean energy_delay_corr, mono_delay_corr?)  (10x, last 2026-01-29)
  ...
```

Code lines are found where Python parses and uses a top-level name of the
instrument, and names mentioned in prose ("then use `las.wp_att`") are
checked as attribute chains. Addresses and file names (`elog.psi.ch`,
`run0552_.json`) are left alone. A name in a table cell that was cut off
(`mono.mono_und_energy_ti`) is not counted. Outside a session the
instrument's names come from its definition in `eco/bernina/`.
`eco.ei_logcheck.check_index(...)` returns the findings with every post
they occur in.

## Lookups while answering (default), and `%ei -q`

The model gets the usual context and may in addition look things up before
it answers, up to five times per question:

| Lookup | What the model gets |
|---|---|
| `search` | more of the index: docs, API, commands, logbook posts |
| `describe` | an object's components and methods with their parameters (`mono`, `xrd.nu`, `scans.ascan`) |
| `check_code` | the code check, on its own code before it answers |
| `storage` | where something is kept (see {doc}`storage`) |

```python
%ei which method of las sets the pump pulse energy?    # with lookups
%ei -q which method of las sets the pump pulse energy? # quick: one answer, no lookups
```

The wait line shows each lookup as it happens ("looking up describe las"),
and the last line of the answer lists them. An answer with lookups takes
longer (often 30 to 60 s instead of 15), and finds things the first search
missed: for the question above, the answer without lookups only said which
names are outdated, with lookups it found the present `las.wp_att`.

- `%ei -q QUESTION` (`--quick`, `--no-tools`): one answer from the found
  context, without lookups. Faster; good for questions the docs answer
  directly.
- `%ei -t QUESTION` (`--tools`): with lookups. It is the default, so `-t`
  only matters when `"tools": false` is set.
- In `~/.eco/ei.json`: `"tools": false` makes `-q` the default,
  `"tool_calls"` (5) sets the limit per question.

If the model endpoint does not support lookups, `%ei` says so once and
answers without them.

All lookups only read. None runs code, moves anything, reads a device's
value or builds a lazy device: `describe` looks at objects the session has
built already (no property is evaluated) and at eco's source otherwise.
What they return goes to the model endpoint like the usual context.

## Guides for the model

For questions about scans and queues, motors, the DAQ and runs, or the
logbooks, the model also gets a short guide written for it: the calls that
exist today and the mistakes answers tend to make. They are the
Markdown files in `eco/ei_packs/`, and escape adds its own for analysis and
live streams (`escape/ei_packs/`). A test checks their code, so a guide that
goes out of date fails the test suite. A file of the same name in
`~/.eco/ei_packs/` replaces one (to try a change), and a new file there adds
a guide. Its front matter's `words` decide which questions get it.
`"packs": 0` switches them off.

Guides are the strongest of four ways to tell `%ei` which way is the right
one. Docs and docstrings can also mark themselves `ei: preferred`,
`ei: legacy -- use X` or `ei: skip`; how and when is on
{doc}`ei_hosts`.

## Follow-up questions

`%ei` keeps the conversation going, so a short follow-up works:

```python
%ei how do I do a mesh scan with two co-moving motors and a third one stepped?
%ei and how do I put that in a queue instead of running it?
%ei -n ...            # a new conversation
```

Ask the way you would ask a person, question mark included: unlike other
IPython lines, `%ei ...?` is not taken as a request for help on its last
word. The answer is printed rather than returned, so nothing is echoed
afterwards; `%ei --paste` puts its code at the prompt, and
`eco.ei.assistant(namespace).last` holds the whole answer with the items it
was given (`.hits`).

## Asking back before answering

A beamline question is often several tasks in one sentence, with words
that can mean more than one thing in eco:

```python
%ei how do I scan the I0 normalized roi intensity of det_diff against diffraction angle and bin the result to the fel xpos of mon_opt?
```

Which axis is "the diffraction angle", which of det_diff's ROIs, binned
within each angle step or used to correct the angle? Answering straight
away means silently picking one reading. For such questions `%ei` first
*reads* the question (one more model call, with the same read-only
lookups): it splits it into pieces, finds what each maps to in eco and
escape, what can happen live in the scan and what only afterwards from the
recorded data, and what is left open. Each open point is one of three
kinds:

- **ask** -- only you can say (your sample, your intent, your numbers).
  In a terminal they are asked, numbered, with a default in brackets:
  type an answer, Enter takes the default, `q` stops without answering.
- **assume** -- a sensible default exists (300 shots per step). Shown
  before the answer and stated at its top ("Assumed: ...").
- **guideline** -- should be the same for everyone, but nothing in the
  docs or guides settles it yet (ratio of sums or mean of ratios?).
  Answered with its default, and logged for eco's maintainers
  (`~/.eco/ei_guideline_questions.jsonl`, private to the account;
  `%ei --guidelines` lists them).

```text
eco.ei: before answering, 2 questions (Enter takes the default, q stops):
  1. Which axis is the diffraction angle?  [xrd.eta]
     > xrd.mu
  2. Which ROI?
     > roi 1
eco.ei: assumed: How many shots per step: 300; Ratio of sums or mean of ratios: ratio of sums
```

The answer then starts with the assumptions it relies on, gives the scan
and the analysis as separate code blocks, and says what cannot be done
live. The footer counts what was settled how; a follow-up question knows
your answers. Each piece is also searched for on its own, so a question
that is half scan, half escape analysis gets context for both halves.

Only questions that name several operations ("scan ... against ... and
bin") are read first; "how do I set the attenuator to 10%" is answered
directly as before, and so is a short follow-up. `%ei -a ...` reads this
question in any case, `%ei -d ...` answers directly; `"ask_back"` in
`~/.eco/ei.json` is `"auto"` (default), `true` or `false`. In the browser,
desktop and Jupyter nothing is asked: the defaults are used and stated.

**Settling a guideline question** is how `%ei` learns: write the decision
into a guide (`eco/ei_packs/`, see below). The reading instruction says
that a point a guide settles is not a question, so from then on the model
follows the guide instead of asking.

## When `%ei` falls short: the gap log

`%ei` keeps a log of answers that were probably not good enough, so that
eco's maintainers can see what to improve: a function eco lacks, a doc
nobody finds, a guide that should settle a convention, a lookup the model
needs, or a model that is not up to the question. An answer goes in when a
warning sign fires while answering, at no cost:

- nothing in the index matched;
- its code still does not fit eco after the correction round;
- lookups found nothing, or the lookup budget ran out;
- reading the question found steps that are not possible today, or words
  that map to nothing in eco;
- the answer itself says something does not exist or is not possible;
- you asked the same thing again in other words (the earlier answer goes
  in);
- you flagged it: `%ei --flag forgot the daq`.

The model then assesses that answer once more, in the background after
the answer is shown: how good it is, the main reason it fell short, what
is missing (function, doc, guide, tool, data, model) and what to do first.
`%ei --gaps` lists what is missing, the most frequent first, and the
latest weak answers with the reason.

The log is `~/.eco/ei_gaps.jsonl`, readable only by your account
(`$ECO_EI_GAP_LOG` puts it elsewhere). `"gap_log"` in `~/.eco/ei.json`:
`"auto"` (default), `true` (assess every answer), `"signals"` (log the
warning signs without the extra model call), `false` (off).

## Asking by voice: `%ei listen`

```python
%ei listen               # speak; a pause of about a second ends the question
%ei listen -e            # put what was heard at the next prompt, to correct it first
%ei listen question.wav  # a recording instead of the microphone (over ssh)
```

The speech is turned into text on this machine with a local Whisper model;
nothing of it is sent anywhere. The text then goes the same way as a typed
question, and `%ei` prints what it heard. Device names are hard for a
speech recogniser, so the session's names are given to it as a spelling
hint; check them, or use `-e` and fix them before asking.

It needs the optional extra: `pip install "eco-suite[voice]"`
(faster-whisper, and sounddevice for the microphone, which needs the
system's PortAudio). The first use downloads the model (`base.en`, about
150 MB). Settings go under `"listen"` in `~/.eco/ei.json`: `model`
(`"small.en"` is slower and better), `language`, `silence_s`, `max_s`,
`wait_s`. Only tested with recordings so far, not yet with a microphone at
the beamline.

## In a terminal

From the moment you ask, a terminal shows a spinner with the step `%ei`
is at (updating the index, searching, asking the model) and the seconds
waited, under a small animation picked at random, never the same twice in
a row: a chicken working on the chicken-and-egg question, an electron
lasing through an undulator, a coffee brewing, a cat after a laser dot, a
scan finding its peak, a pump and a probe pulse meeting at time zero, the
detector robot swinging its arm, powder rings growing on a detector, tasks
riding a conveyor into the DAQ, a Bragg reflection. `"wait_animations"` in
`~/.eco/ei.json` is the share of questions that get one (1: all; 0: only
the spinner). Jupyter, qtconsole and output that is not a terminal get
neither.

The answer is shown as the model writes it, in full, rendered by
[rich](https://github.com/Textualize/rich) block by block: a paragraph, a
list, a heading, a table or a code block is printed for good as soon as the
next one begins, with headings at the left margin, bullets and numbers in
colour, tables drawn, and code highlighted as Python on a background of its
own. The block being written is shown below them, rendered as well and
redrawn as the words arrive (its last lines when it is taller than the
screen). Nothing printed is erased again, so a long answer ends up whole in
the scrollback. Paragraphs are not wrapped wider than 110 columns. When the
code check asks the model for a correction, the corrected answer follows
the first one, marked.

**Ctrl-C** stops the answer; what was written stays on the screen, marked
incomplete. In `~/.eco/ei.json`:

| key | values |
|---|---|
| `"render"` | `"rich"` (default); `"glow"`: each line styled as it comes, then the whole answer drawn again by [glow](https://github.com/charmbracelet/glow) if it still fits on the screen (as before 2026-12-14); `"plain"`: each line styled, nothing else |
| `"theme"` | `"auto"` (default: light or dark from `$COLORFGBG`, otherwise dark), `"dark"`, `"light"` -- the colours of the code blocks |

## The session's magics

A magic's help is often put together when the magic is registered (`%queue`
lists its sub-commands that way), so it is not in eco's source for the
index to find. `%ei` therefore reads the help of every magic registered in
the running session (not IPython's own) and gives it to the model as an
authoritative item whenever the question names the magic: `%queue`, or
just "queue"/"queues", or the name together with the word "magic". The
model's lookups can fetch it too (`describe('%queue')`).

## When you doubt an answer

A follow-up like "isn't there ...?", "doesn't it have ...?" or "are you
sure?" searches the docs, the API and the magics again on that question
alone, and the model is told to look again instead of repeating itself.
The model is also told not to claim that something does not exist unless
the context shows the complete list it would be in (a magic's help is
one).

## Typed without `%ei`

A line at the prompt that is not Python but reads like a question --
"how do I queue a scan twice?", "hmm doesn't the queue magic have
repetitions?" -- is not shown as a `SyntaxError`; you are asked
`ask %ei? [Y/n]` instead. Enter asks it; `n` shows the SyntaxError as
before. Lines that start with a name the session knows (`mv mot 5`, `ls
-la`), magics, `obj?` help requests and code with a typo are left alone.
`"ask_on_syntax_error"` in `~/.eco/ei.json`: `"ask"` (default), `"always"`
(no question), `false` (off).

## Feature requests: `%ei --wish`

When `%ei` says something does not exist and you think it should, record
it:

```python
%ei --wish a repeat count for %queue
%ei --wishes          # what has been asked for, newest first
```

The wish is stored with the last question and answer, as a file of its own
in the shared folder's `wishes/` (else `~/.eco/ei_wishes`), for eco's
maintainers. An answer that says something is not there ends with a
reminder of `--wish`.

## In the browser

`%ei -b` shows the answer as a page in the browser, `%ei -b QUESTION` asks
and shows it there:

```text
%ei -b what trigger settings did we use for the tapedrive?
%ei -b                      # the last answer, or the last search listing
```

The page has the answer, the numbered sources and, below them, every
source in its context. The citations in the answer and the numbers in the
source list link there.

A SciLog source is read from SciLog again while the page is made: as it
looks in SciLog, with its tables and images, between the three posts written
before and the three after it in the same logbook. The cited post is
highlighted. It is read as the account `%ei` indexes SciLog with (your token,
or the beamline account). Without SciLog (no network, no token), the page
shows the indexed text, as `%ei --open N` does; so does every other kind of
source. The machine's elog entries link to the elog.

The pages are kept in `~/.eco/ei_pages`, readable only by you because they
hold SciLog posts. SciLog's images are saved next to each page, and the last
30 pages are kept. A browser is started only on a machine with a display
and not over ssh; otherwise `%ei -b` prints where the page is.

```{admonition} Did you know?
:class: tip

A search without a model works with `-b` too: `%ei -s tapedrive` and then
`%ei -b` puts every match on one page, each SciLog post between its
neighbours.
```

## In eco desktop

The **Ask** menu opens the same assistant as a panel (Ctrl+Shift+A), with a
model choice and a **Search only** switch. **To Console** puts the answer's
code at the console prompt, without running it. The menu also updates the
index, updates SciLog (the last choice of logbooks, else Bernina's) and
indexes a notes folder.

## All options

| Command | Does |
|---|---|
| `%ei QUESTION` | Ask (a follow-up to the previous question). |
| `%%ei` | Ask a question longer than one line. |
| `%ei -n QUESTION`, `--new` | Start a new conversation. |
| `%ei -b [QUESTION]`, `--browser` | Ask and show the answer in the browser, with each SciLog source between its neighbouring posts; without a question, the last answer or listing. |
| `%ei -a QUESTION`, `--ask-back` | Read the question first and ask back, even a simple one. |
| `%ei -d QUESTION`, `--direct` | Answer directly, without reading the question first. |
| `%ei --guidelines` | Open points %ei could not settle from the guides, for eco's maintainers. |
| `%ei --flag [NOTE]` | Log the last answer as not good enough, with the model's view of what was missing. |
| `%ei --gaps` | What %ei could not answer well and what was missing, for eco's maintainers. |
| `%ei --wish TEXT` | Record a feature you are missing, with the last question and answer (shared folder). |
| `%ei --wishes [N]` | The recorded wishes, newest first. |
| `%ei --shared [PATH]` | What the shared folder holds (elog entries, howto indexes, wishes); with PATH, use that folder (saved). |
| `%ei -q QUESTION`, `--quick`, `--no-tools` | Ask for one quick answer, without the model's lookups. |
| `%ei -t QUESTION`, `--tools` | Ask with lookups (the default; matters only with `"tools": false`). |
| `%ei -s WORDS`, `--search` | Only search, without the model: the matching docs, API, command history, logbook entries and notes. |
| `%ei -m MODEL [QUESTION]`, `--model` | Switch the model (kept for the session). |
| `%ei --paste` | Put the last answer's code at the next prompt. |
| `%ei listen [-e] [FILE]` | Ask by voice (or from an audio file), transcribed on this machine; `-e` to edit the text first. |
| `%ei --open N` | Source N of the last answer (or listing) in its context. |
| `%ei --bad TEXT` | Commands containing TEXT that gave warnings or errors, worst first. |
| `%ei --check-logs [DAYS\|TEXT]` | Code in the indexed logbooks that does not fit eco today, most frequent first. |
| `%ei --index` | Update the search index now. |
| `%ei --rebuild` | Remove the search index and build it again from scratch (minutes). |
| `%ei --scilog [pgroup]` | Index the logbooks of one pgroup (no pgroup: the last choice, else Bernina's). |
| `%ei --scilog-token [new]` | Who reads SciLog here: your token (and until when), or the beamline account; asks for a token if neither works. |
| `%ei --scilog-logbooks FILTERS` | The logbooks that account can read; filters `--location`, `--pgroup`, `--name`. |
| `%ei --scilog-index FILTERS` | Index those logbooks' new posts (`--all` for every one; no filter: the last choice; `--rebuild`: all posts again). |
| `%ei --scilog-search TEXT` | SciLog's own search over everything you can read, live. |
| `%ei --elog [--rebuild]` | Update the elog entries now (`--rebuild`: all of them again). |
| `%ei --notes PATH` | Index a folder of notes (.txt, .md, .pdf). |
| `%ei --examples PATH` | Index notebooks (code cells) as usage examples, for this session. |
| `%ei --scan PATH ...` | Add notes from pictures, PDFs and text files (needs the model). |
| `%ei --scan-image VAR` | Add a note from an image in the session (needs the model). |
| `%ei --webcam` | Add notes from webcam pictures (needs the model). |
| `%ei --key` | Look for the API key again, after adding one. |
| `%ei --models` | Models the server offers. |
| `%ei --mine-howtos [elog\|scilog\|notes\|all] [--since DATE] [--pgroup P] [--contains W] [--limit N]` | Find howto material in the logbooks with the model, then review it. |
| `%ei --mine-review [--text]`, `--mine-export`, `--mine-status` | Review what is undecided; write the accepted ones as a howto index and Markdown; counts. |
| `%ei --howtos [on \| off]` | List the dated howto indexes, or switch them on or off (saved). |
| `%ei --config` | Print the settings, `~/.eco/ei.json` merged with the defaults. |
| `%ei -h`, `--help` | The full list, with examples. |
| `%ei` | Model, where the API key came from, and the options. |

From Python: `eco.ei.ask("...")`.

