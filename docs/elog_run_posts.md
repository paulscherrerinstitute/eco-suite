# Short run posts in SciLog, details on click

Scans repeat, and each run should still have its own logbook entry. The
status table that used to fill every entry made the logbook long and hard to
read. So an entry now has **one line**, and everything else is **attached**
and opened only when wanted:

```text
#### Run 1234: sample A, 300 K — ascan: xrd.x 0→1 mm (11 pts)
📎 run1234_status.html   the status table and the full status as a tree that opens on click
📎 status_….json         the full status, for programs (as before)
```

A post with a plot (a counter's end-of-scan post, or `status_to_elog(figures=...)`)
also has the plot twice: a **PNG shown in the post** and the same plot as an
**interactive page to open on click** (zoom, pan, log scale, values on hover).

## Why attachments

SciLog shows a post's text and images, nothing that folds open or runs a
script: its editor (CKEditor 5) drops `<details>`, and the SciLog viewer
(`scilog-viewer`, {doc}`scilog_viewer`) cleans posts to the same few tags. An
attached HTML page is the one place for more, and the viewer already shows it
well: as a bar with **▶ Show the interactive plot**, loaded only on that click.

## Why it is safe to run a script from the logbook

Anyone who can post can attach an HTML page, so its script must not reach
anything when it runs. Two layers:

1. **The viewer** (scilog-viewer, `server.py` `_File` and `static/app.js`
   `runPlot`): the page is loaded only on click, into an iframe served with
   `Content-Security-Policy: sandbox allow-scripts`. It runs in an origin of
   its own: no cookie, no SciLog token, no access to the viewer's page.
2. **The page itself** (`eco.utilities.elog_html.CSP`): every page eco writes
   carries its own policy, `default-src 'none'` with inline script and style
   only. It cannot load or send anything (no fetch, no images or fonts from
   elsewhere, no forms), also when opened outside the viewer, e.g. downloaded
   from SciLog.

So the plot is written without libraries: a ~250-line canvas script in
`elog_html.py`, its data inline as JSON. A plot made with plotly or bokeh
would need their script from a CDN, which the policy forbids (and which fails
offline); embedding them makes every attachment several MB.

Checked in Chromium (Playwright) in an iframe like the viewer's: the page
draws, hover/zoom/log/legend work, and `fetch`, `document.cookie` and
`parent.document` all fail inside it.

## Where the code is

| What | Where |
|---|---|
| Scan title, e.g. `ascan: xrd.x 0→1 mm (11 pts)` | `eco/acquisition/scan_title.py`: `scan_title(dict)` (generic), `eco_scan_title(scan)` (a StepScan, its `scan_info` or a scan_info file) |
| Run heading `Run n: description — title` | `eco/acquisition/daq_client.py`: `run_elog_heading`, `Daq.scan_message_to_elog` (a start-of-scan callback) |
| Table as attachment, figures, full status tree | `eco/elements/assembly.py`: `Assembly.status_to_elog(attach_display="file", display_filename=..., figures=[fig], figure_stem=...)` |
| Pages: wrapper with CSP, dict tree, interactive plot | `eco/utilities/elog_html.py`: `html_page`, `dict_tree_html`/`dict_to_html`, `interactive_plot_html(fig or data)`, `plot_files(fig, stem, dir)` |
| Counter end-of-scan post (PNG + interactive) | `eco/acquisition/counters.py` `CounterValue.store_arrays`, `eco/acquisition/epics_data.py` |
| Tests | `tests/test_scan_title.py`, `tests/test_elog_html.py` |

## Trying it

```python
from eco.utilities import elog_html
open("plot.html", "w").write(elog_html.interactive_plot_html(fig))   # any matplotlib figure
scilog.post("my plot", Path("plot.png"), Path("plot.html"), text_encoding="html")
```

Without eco: `python eco/utilities/elog_html.py demo.html` writes a demo page
(the module imports nothing from eco).

In the plot: drag to zoom to a box, shift+drag (or the right button) to pan,
click once and then the wheel to zoom (alt: y only, shift: x only; before the
click the wheel scrolls the logbook), double-click for all data, **log x** /
**log y**, click a legend entry to hide a trace. Panels of a figure with a
shared x axis zoom together.

`plot_data_from_figure` reads lines, error bars (symmetric y errors) and
scatter points, axis labels and log scales of each axes. Images (`imshow`),
filled areas and twin axes are not read yet.

## Next steps

- **Plots in the DAQ run post.** The post is made at the start of a run, when
  there is no data yet. Two ways: post the plot at the end of the run as a
  second, short post; or add it to the run's post. For the latter the post's
  id is needed: `scilog` 5.1's `send_logbook_message` returns nothing, so
  `Elog.post` (in `eco/utilities/elog_scilog.py`) would have to post with
  `log.core.post_snippet(...)`, which returns the snippet, and keep its id;
  at the end of the run `log.append_files_to_snippet(snippet, [png, html])`
  adds the files. (Today `scan.counter_scratch(daq.name)["elog_id"]` is
  `None` for that reason.)
- **The viewer's button label.** scilog-viewer labels every HTML attachment
  "▶ Show the interactive plot", also the status page. In
  `scilog_viewer/static/app.js`, `preparePlot` could choose it by name, e.g.

  ```js
  const what = /status|table/i.test(name) ? "the table" : "the interactive plot";
  el("button", { onclick: () => runPlot(span, id) }, `▶ Show ${what}`),
  ```

  and the iframe's height (480 px in `app.css`) could follow the page.
