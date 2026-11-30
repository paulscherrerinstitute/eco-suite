"""Self-contained HTML pages for logbook attachments.

SciLog shows a post's text and images, nothing that folds open or reacts to
the mouse. So a run's post stays short (one heading, see
``eco.acquisition.daq_client.run_elog_heading``) and the rest goes into
attachments built here:

- ``html_page(body)``: any HTML fragment (e.g. a status table) as a page.
- ``dict_tree_html(data)`` / ``dict_to_html(data)``: a nested dict as a tree
  whose sections open on click (plain <details>, no script).
- ``interactive_plot_html(fig_or_data)``: a plot one can zoom, pan, switch
  to log scale and read values from -- from a matplotlib figure or plain
  data. ``plot_files(fig, ...)`` writes it next to a PNG of the same
  figure: the PNG to be seen in the post, the HTML to open on click.

How the plot is opened safely
-----------------------------
The SciLog viewer (scilog-viewer package) shows an ``.html`` attachment as a
bar with a button; only a click loads it, into an iframe served with
``Content-Security-Policy: sandbox allow-scripts`` -- an origin of its own,
without the viewer's cookie, token or page. SciLog shows it as a file link.
The pages here add their own policy on top (``CSP`` below): nothing is
loaded from or sent to anywhere, all script and data are inline. So also an
attachment opened outside the viewer cannot reach the network. Do not add
CDN scripts (plotly, bokeh) here: that would need network access, and the
plot would break offline.

Everything here is plain Python and has no dependency (matplotlib only for
``plot_data_from_figure`` on a figure that exists anyway).
"""

import html
import json
import math
import uuid
from pathlib import Path

#: the pages' own Content-Security-Policy: inline script/style only, no
#: network at all (connect, images, fonts, frames, forms)
CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data:; base-uri 'none'; form-action 'none'"
)

PAGE_CSS = """
:root { color-scheme: light dark; --fg: #1f2328; --muted: #656d76; --line: #d0d7de;
        --bg: #ffffff; --accent: #0969da; }
@media (prefers-color-scheme: dark) {
  :root { --fg: #e6edf3; --muted: #8d96a0; --line: #30363d; --bg: #0d1117; --accent: #4493f8; }
}
body { font-family: -apple-system, "Segoe UI", Helvetica, Arial, sans-serif; font-size: 13px;
       margin: 8px; color: var(--fg); background: var(--bg); }
h1, h2, h3 { font-size: 14px; margin: 14px 0 6px; }
table { border-collapse: collapse; }
th, td { padding: 2px 8px; text-align: left; vertical-align: top;
         border-bottom: 1px solid var(--line); }
th { position: sticky; top: 0; background: var(--bg); }
details { margin-left: 14px; }
summary { cursor: pointer; font-weight: 600; }
summary:hover { color: var(--accent); }
.leaf { margin-left: 14px; font-family: Menlo, Consolas, monospace; }
.leaf .key { font-weight: 600; }
.leaf .val { color: #1a7f37; }
@media (prefers-color-scheme: dark) { .leaf .val { color: #3fb950; } }
"""


def html_page(body, title="", css=PAGE_CSS, head=""):
    """`body` (an HTML fragment) as a self-contained page with the CSP."""
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<meta http-equiv='Content-Security-Policy' content=\"{CSP}\">"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{html.escape(title)}</title><style>{css}</style>{head}"
        f"</head><body>{body}</body></html>"
    )


# --------------------------------------------------------------------------
# a nested dict as a tree that opens on click


def dict_tree_html(obj, key=None, open_levels=1, _level=0):
    """A value as nested <details>/<summary> (no script). Dicts down to
    `open_levels` start open, lists and deeper dicts closed."""
    if isinstance(obj, dict):
        label = html.escape(str(key)) if key is not None else "{ }"
        inner = "".join(
            dict_tree_html(v, k, open_levels, _level + 1) for k, v in obj.items()
        ) or "<div class='leaf'><em>empty</em></div>"
        is_open = " open" if _level < open_levels else ""
        return f"<details{is_open}><summary>{label}</summary>{inner}</details>"
    if isinstance(obj, (list, tuple)):
        label = f"{html.escape(str(key))} [{len(obj)}]" if key is not None else f"[{len(obj)}]"
        inner = "".join(
            dict_tree_html(v, i, open_levels, _level + 1) for i, v in enumerate(obj)
        ) or "<div class='leaf'><em>empty</em></div>"
        return f"<details><summary>{label}</summary>{inner}</details>"
    keytxt = f"<span class='key'>{html.escape(str(key))}:</span> " if key is not None else ""
    return f"<div class='leaf'>{keytxt}<span class='val'>{html.escape(repr(obj))}</span></div>"


def dict_to_html(data, title="data", open_levels=1):
    """A nested dict/list as a page of its own, sections opening on click."""
    return html_page(dict_tree_html(data, key=title, open_levels=open_levels), title=title)


def write_dict_html(data, filepath=None, title="data", directory=""):
    """Write dict_to_html(data) and return its Path; by default
    '<title>_<uuid>.html' in `directory` (or the current directory)."""
    if filepath is None:
        fname = f"{title}_{uuid.uuid4().hex[:8]}.html"
        filepath = Path(directory) / fname if directory else Path(fname)
    filepath = Path(filepath)
    filepath.write_text(dict_to_html(data, title=title), encoding="utf-8")
    return filepath


# --------------------------------------------------------------------------
# interactive plot
#
# Data model (what plot_data_from_figure makes and the page's script reads):
#   {"title": str, "sharex": bool,
#    "panels": [{"title", "xlabel", "ylabel", "xlog": bool, "ylog": bool,
#                "traces": [{"name", "color", "x": [...], "y": [...],
#                            "yerr": [...] or None, "lines": bool, "markers": bool}]}]}
# Numbers that are not finite become null.


def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _nums(values):
    return [_num(v) for v in values]


def trace(x, y, name="", yerr=None, color=None, lines=True, markers=True):
    """One trace of the plot data model, from plain sequences."""
    return {
        "name": str(name), "color": color, "x": _nums(x), "y": _nums(y),
        "yerr": None if yerr is None else _nums(yerr), "lines": lines, "markers": markers,
    }


def _color(c):
    try:
        from matplotlib.colors import to_hex

        return to_hex(c)
    except Exception:
        return None


def _errorbar_yerr(container, n):
    """The symmetric y error of an ErrorbarContainer, per point (None where
    a point has none, all None if it has no vertical bars)."""
    _line, _caps, barcols = container.lines
    for col in barcols or ():
        segs = [s for s in col.get_segments()]
        if len(segs) != n:
            continue
        full = [s for s in segs if len(s) >= 2]
        # vertical bars: x equal at both ends
        if full and all(abs(s[0][0] - s[-1][0]) <= 1e-12 * max(1.0, abs(s[0][0])) for s in full):
            return [abs(s[-1][1] - s[0][1]) / 2 if len(s) >= 2 else None for s in segs]
    return None


def plot_data_from_figure(fig, title=None):
    """The plot data model of a matplotlib figure: per axes its lines,
    error bars and scatter points, labels and log scales."""
    from matplotlib.container import ErrorbarContainer
    from matplotlib.collections import PathCollection

    panels = []
    for ax in fig.get_axes():
        if not ax.get_visible():
            continue
        traces, used = [], set()
        for cont in ax.containers:
            if isinstance(cont, ErrorbarContainer) and cont.lines[0] is not None:
                line = cont.lines[0]
                x, y = line.get_xdata(), line.get_ydata()
                used.add(id(line))
                traces.append(trace(
                    x, y, name=cont.get_label() or line.get_label(),
                    yerr=_errorbar_yerr(cont, len(x)), color=_color(line.get_color()),
                    lines=line.get_linestyle() not in ("None", "", " "),
                    markers=line.get_marker() not in (None, "None", "", " "),
                ))
        for line in ax.get_lines():
            if id(line) in used or not line.get_visible():
                continue
            x, y = line.get_xdata(), line.get_ydata()
            if len(x) == 0:
                continue
            traces.append(trace(
                x, y, name=line.get_label(), color=_color(line.get_color()),
                lines=line.get_linestyle() not in ("None", "", " "),
                markers=line.get_marker() not in (None, "None", "", " "),
            ))
        for col in ax.collections:
            if isinstance(col, PathCollection) and len(col.get_offsets()):
                off = col.get_offsets()
                fc = col.get_facecolor()
                traces.append(trace(
                    [p[0] for p in off], [p[1] for p in off], name=col.get_label(),
                    color=_color(fc[0]) if len(fc) else None, lines=False, markers=True,
                ))
        for t in traces:  # matplotlib's placeholder labels
            if t["name"].startswith("_"):
                t["name"] = ""
        panels.append({
            "title": ax.get_title(), "xlabel": ax.get_xlabel(), "ylabel": ax.get_ylabel(),
            "xlog": ax.get_xscale() == "log", "ylog": ax.get_yscale() == "log",
            "traces": traces,
        })
    if title is None:
        title = fig._suptitle.get_text() if getattr(fig, "_suptitle", None) else ""
    xs = [ax.get_shared_x_axes() for ax in fig.get_axes()]
    sharex = len(panels) > 1 and all(
        xs[0].joined(fig.get_axes()[0], a) for a in fig.get_axes()[1:]
    )
    return {"title": title, "sharex": sharex, "panels": panels}


def _script_json(data):
    """JSON safe inside a <script> element."""
    return (
        json.dumps(data, separators=(",", ":"), allow_nan=False)
        .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    )


_PLOT_CSS = PAGE_CSS + """
body { margin: 0; padding: 6px 8px; user-select: none; -webkit-user-select: none; }
.bar { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin-bottom: 4px; }
.bar .title { font-weight: 600; margin-right: auto; }
.bar button { font: inherit; padding: 2px 8px; border: 1px solid var(--line); border-radius: 6px;
              background: transparent; color: var(--fg); cursor: pointer; }
.bar button[aria-pressed="true"] { background: var(--accent); border-color: var(--accent); color: #fff; }
.hint { color: var(--muted); font-size: 11px; }
.panel { position: relative; margin-bottom: 6px; }
.panel canvas { display: block; width: 100%; touch-action: none; cursor: crosshair; }
.panel.active canvas { outline: 2px solid var(--accent); outline-offset: -2px; border-radius: 4px; }
.legend { display: flex; flex-wrap: wrap; gap: 2px 12px; padding-left: 56px; }
.legend span { cursor: pointer; }
.legend span.off { opacity: .35; text-decoration: line-through; }
.legend i { display: inline-block; width: 14px; height: 3px; margin-right: 4px; vertical-align: middle; }
.tip { position: absolute; pointer-events: none; background: var(--bg); color: var(--fg);
       border: 1px solid var(--line); border-radius: 4px; padding: 2px 6px; font-size: 11px;
       white-space: nowrap; display: none; font-family: Menlo, Consolas, monospace; }
"""

# The page's script: no library, ~250 lines. One canvas per panel; shared x
# zoom when the figure shares x. Drag: zoom to the box. Shift+drag (or the
# right button): pan. Wheel: zoom at the cursor, only after a click into the
# plot (so the logbook still scrolls past it). Double-click: back to all data.
_PLOT_JS = r"""
"use strict";
const D = JSON.parse(document.getElementById("plot-data").textContent);
const PAL = ["#1f77b4","#ff7f0e","#2ca02c","#d62728","#9467bd","#8c564b","#e377c2","#7f7f7f","#bcbd22","#17becf"];
const M = { l: 56, r: 10, t: 8, b: 34 };
const css = (n) => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const fmt = (v) => { if (v == null) return "–"; const a = Math.abs(v);
  return a !== 0 && (a < 1e-3 || a >= 1e5) ? v.toExponential(3) : +v.toPrecision(5) + ""; };
const fwd = (v, log) => log ? (v > 0 ? Math.log10(v) : NaN) : v;
const inv = (u, log) => log ? Math.pow(10, u) : u;

function ticks(lo, hi, log) {          // in transformed units
  if (log) { const out = [], a = Math.ceil(lo), b = Math.floor(hi), step = Math.max(1, Math.ceil((b - a + 1) / 8));
    for (let e = a; e <= b; e += step) out.push(e); if (out.length >= 2) return out; }
  const span = hi - lo || 1, raw = span / 6, p = Math.pow(10, Math.floor(Math.log10(raw)));
  const st = [1, 2, 2.5, 5, 10].map((m) => m * p).find((s) => s >= raw) || raw;
  const out = []; for (let v = Math.ceil(lo / st) * st; v <= hi + st * 1e-9; v += st) out.push(Math.abs(v) < st * 1e-9 ? 0 : v);
  return out;
}
function extent(vals, log) {
  let lo = Infinity, hi = -Infinity;
  for (const v of vals) { const u = fwd(v, log); if (Number.isFinite(u)) { if (u < lo) lo = u; if (u > hi) hi = u; } }
  if (lo === Infinity) return [0, 1];
  if (lo === hi) { const d = Math.abs(lo) * 0.05 || 0.5; return [lo - d, hi + d]; }
  const pad = (hi - lo) * 0.04; return [lo - pad, hi + pad];
}

const panels = [];
function home(P) {
  const xs = [], ys = [];
  for (const t of P.d.traces) { if (t.off) continue; xs.push(...t.x);
    t.y.forEach((y, i) => { ys.push(y); if (t.yerr && t.yerr[i] != null && y != null) { ys.push(y - t.yerr[i], y + t.yerr[i]); } }); }
  return { x: extent(xs, P.xlog), y: extent(ys, P.ylog) };
}
function homeAll() {
  for (const P of panels) { const h = home(P); P.vx = h.x; P.vy = h.y; }
  if (D.sharex && panels.length) { const lo = Math.min(...panels.map((P) => P.vx[0])), hi = Math.max(...panels.map((P) => P.vx[1]));
    for (const P of panels) P.vx = [lo, hi]; }
}
function setX(P, vx) { if (D.sharex) for (const Q of panels) Q.vx = vx.slice(); else P.vx = vx; }

function size(P) {
  // the panels share the frame's height (the viewer's frame is 480 px, resizable)
  const other = P.el.offsetHeight - P.cv.offsetHeight + 4, chrome = document.body.scrollHeight
    - panels.reduce((a, Q) => a + Q.el.offsetHeight, 0) + 8;
  P.h = Math.max(140, Math.min(420, Math.floor((window.innerHeight - chrome) / panels.length) - other));
  const w = P.cv.clientWidth, h = P.h, r = window.devicePixelRatio || 1;
  if (P.cv.width !== Math.round(w * r) || P.cv.height !== Math.round(h * r)) { P.cv.width = Math.round(w * r); P.cv.height = Math.round(h * r); }
  P.cv.style.height = h + "px"; P.ctx.setTransform(r, 0, 0, r, 0, 0); P.w = w;
}
const X = (P, u) => M.l + (u - P.vx[0]) / (P.vx[1] - P.vx[0]) * (P.w - M.l - M.r);
const Y = (P, u) => P.h - M.b - (u - P.vy[0]) / (P.vy[1] - P.vy[0]) * (P.h - M.t - M.b);
const UX = (P, px) => P.vx[0] + (px - M.l) / (P.w - M.l - M.r) * (P.vx[1] - P.vx[0]);
const UY = (P, py) => P.vy[0] + (P.h - M.b - py) / (P.h - M.t - M.b) * (P.vy[1] - P.vy[0]);

function draw(P) {
  size(P); const c = P.ctx, fg = css("--fg"), muted = css("--muted"), line = css("--line");
  c.clearRect(0, 0, P.w, P.h); c.font = "11px sans-serif"; c.lineWidth = 1;
  c.strokeStyle = line; c.fillStyle = muted;
  c.textAlign = "center"; c.textBaseline = "top";
  for (const u of ticks(P.vx[0], P.vx[1], P.xlog)) { const x = X(P, u); if (x < M.l - .5 || x > P.w - M.r + .5) continue;
    c.beginPath(); c.moveTo(x, M.t); c.lineTo(x, P.h - M.b); c.stroke(); c.fillText(fmt(inv(u, P.xlog)), x, P.h - M.b + 3); }
  c.textAlign = "right"; c.textBaseline = "middle";
  for (const u of ticks(P.vy[0], P.vy[1], P.ylog)) { const y = Y(P, u); if (y < M.t - .5 || y > P.h - M.b + .5) continue;
    c.beginPath(); c.moveTo(M.l, y); c.lineTo(P.w - M.r, y); c.stroke(); c.fillText(fmt(inv(u, P.ylog)), M.l - 4, y); }
  c.strokeStyle = muted; c.strokeRect(M.l, M.t, P.w - M.l - M.r, P.h - M.t - M.b);
  c.fillStyle = fg; c.textAlign = "center"; c.textBaseline = "bottom";
  if (P.d.xlabel) c.fillText(P.d.xlabel + (P.xlog ? " (log)" : ""), (M.l + P.w - M.r) / 2, P.h - 1);
  if (P.d.ylabel) { c.save(); c.translate(11, (M.t + P.h - M.b) / 2); c.rotate(-Math.PI / 2); c.textBaseline = "middle";
    c.fillText(P.d.ylabel + (P.ylog ? " (log)" : ""), 0, 0); c.restore(); }
  c.save(); c.beginPath(); c.rect(M.l, M.t, P.w - M.l - M.r, P.h - M.t - M.b); c.clip();
  for (const t of P.d.traces) { if (t.off) continue; c.strokeStyle = c.fillStyle = t.color; c.lineWidth = 1.5;
    const pts = t.x.map((x, i) => [X(P, fwd(x, P.xlog)), Y(P, fwd(t.y[i], P.ylog))]);
    if (t.lines) { c.beginPath(); let pen = false;
      for (const [x, y] of pts) { if (Number.isFinite(x) && Number.isFinite(y)) { pen ? c.lineTo(x, y) : c.moveTo(x, y); pen = true; } else pen = false; }
      c.stroke(); }
    if (t.yerr) { c.lineWidth = 1; c.beginPath();
      t.yerr.forEach((e, i) => { const y = t.y[i]; if (e == null || y == null) return; const x = pts[i][0];
        const a = Y(P, fwd(y - e, P.ylog)), b = Y(P, fwd(y + e, P.ylog));
        if (Number.isFinite(x)) { c.moveTo(x, Number.isFinite(a) ? a : P.h); c.lineTo(x, b); } }); c.stroke(); }
    if (t.markers) for (const [x, y] of pts) if (Number.isFinite(x) && Number.isFinite(y)) { c.beginPath(); c.arc(x, y, 2.8, 0, 7); c.fill(); }
  }
  if (P.box) { c.strokeStyle = css("--accent"); c.setLineDash([4, 3]); const [a, b, e, f] = P.box;
    c.strokeRect(Math.min(a, e), Math.min(b, f), Math.abs(e - a), Math.abs(f - b)); c.setLineDash([]); }
  c.restore();
}
const drawAll = () => panels.forEach(draw);

function nearest(P, px, py) {
  let best = null, bd = 18 * 18;
  for (const t of P.d.traces) { if (t.off) continue;
    t.x.forEach((x, i) => { const dx = X(P, fwd(x, P.xlog)) - px, dy = Y(P, fwd(t.y[i], P.ylog)) - py, d = dx * dx + dy * dy;
      if (d < bd) { bd = d; best = { t, i }; } }); }
  return best;
}

let active = null;
function activate(P) { active = P; panels.forEach((Q) => Q.el.classList.toggle("active", Q === P)); }
document.addEventListener("pointerdown", (e) => { if (!panels.some((P) => P.el.contains(e.target))) activate(null); });

function build(d, k) {
  const el = document.createElement("div"); el.className = "panel";
  if (d.title) { const h = document.createElement("div"); h.className = "hint"; h.style.paddingLeft = M.l + "px"; h.textContent = d.title; el.append(h); }
  const cv = document.createElement("canvas"), tip = document.createElement("div"); tip.className = "tip";
  const leg = document.createElement("div"); leg.className = "legend";
  el.append(cv, tip, leg); document.getElementById("plots").append(el);
  const P = { d, el, cv, tip, ctx: cv.getContext("2d"), xlog: !!d.xlog, ylog: !!d.ylog, h: 200 };
  d.traces.forEach((t, i) => { t.color = t.color || PAL[(i + k) % PAL.length];
    if (!t.name && d.traces.length < 2) return;
    const s = document.createElement("span"), sw = document.createElement("i"); sw.style.background = t.color;
    s.append(sw, t.name || `trace ${i + 1}`); s.title = "click: hide or show";
    s.onclick = () => { t.off = !t.off; s.classList.toggle("off", t.off); drawAll(); }; leg.append(s); });

  let drag = null;
  cv.addEventListener("pointerdown", (e) => { activate(P); cv.setPointerCapture(e.pointerId);
    const r = cv.getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top;
    drag = { x, y, pan: e.shiftKey || e.button === 2, vx: P.vx.slice(), vy: P.vy.slice() }; tip.style.display = "none"; });
  cv.addEventListener("pointermove", (e) => { const r = cv.getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top;
    if (drag && drag.pan) {
      // UX/UY read P.vx/P.vy: measure in the view at drag start, then shift it
      P.vx = drag.vx.slice(); P.vy = drag.vy.slice();
      const ux = (UX(P, drag.x) - UX(P, x)), uy = (UY(P, drag.y) - UY(P, y));
      setX(P, [drag.vx[0] + ux, drag.vx[1] + ux]); P.vy = [drag.vy[0] + uy, drag.vy[1] + uy]; drawAll(); return; }
    if (drag) { P.box = [drag.x, drag.y, x, y]; draw(P); return; }
    const n = nearest(P, x, y);
    if (!n) { tip.style.display = "none"; return; }
    const { t, i } = n, err = t.yerr && t.yerr[i] != null ? ` ± ${fmt(t.yerr[i])}` : "";
    tip.textContent = `${t.name ? t.name + ": " : ""}${fmt(t.x[i])}, ${fmt(t.y[i])}${err}`;
    tip.style.display = "block";
    tip.style.left = Math.min(x + 12, P.w - tip.offsetWidth - 2) + "px"; tip.style.top = Math.max(0, y - 26) + "px"; });
  cv.addEventListener("pointerup", (e) => { if (!drag) return; const b = P.box; P.box = null;
    if (!drag.pan && b && Math.abs(b[2] - b[0]) > 4 && Math.abs(b[3] - b[1]) > 4) {
      setX(P, [UX(P, Math.min(b[0], b[2])), UX(P, Math.max(b[0], b[2]))]);
      P.vy = [UY(P, Math.max(b[1], b[3])), UY(P, Math.min(b[1], b[3]))]; }
    drag = null; drawAll(); });
  cv.addEventListener("pointerleave", () => { tip.style.display = "none"; });
  cv.addEventListener("contextmenu", (e) => e.preventDefault());
  cv.addEventListener("dblclick", () => { homeAll(); drawAll(); });
  cv.addEventListener("wheel", (e) => { if (active !== P) return; e.preventDefault();
    const r = cv.getBoundingClientRect(), ux = UX(P, e.clientX - r.left), uy = UY(P, e.clientY - r.top), f = Math.exp(e.deltaY * 0.0015);
    if (!e.altKey) setX(P, [ux + (P.vx[0] - ux) * f, ux + (P.vx[1] - ux) * f]);
    if (!e.shiftKey) P.vy = [uy + (P.vy[0] - uy) * f, uy + (P.vy[1] - uy) * f];
    drawAll(); }, { passive: false });
  panels.push(P);
}

document.getElementById("title").textContent = D.title || "";
D.panels.forEach(build);
function toggle(id, key) { const b = document.getElementById(id);
  b.onclick = () => { const on = b.getAttribute("aria-pressed") !== "true"; b.setAttribute("aria-pressed", on);
    panels.forEach((P) => { P[key] = on; }); homeAll(); drawAll(); };
  b.setAttribute("aria-pressed", panels.length > 0 && panels.every((P) => P[key])); }
toggle("logx", "xlog"); toggle("logy", "ylog");
document.getElementById("reset").onclick = () => { homeAll(); drawAll(); };
homeAll(); drawAll();
window.addEventListener("resize", drawAll);
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", drawAll);
"""


def interactive_plot_html(fig_or_data, title=None):
    """A self-contained page with an interactive plot of a matplotlib figure,
    or of the plot data model (see ``trace`` and ``plot_data_from_figure``)."""
    if isinstance(fig_or_data, dict):
        data = dict(fig_or_data)
        if title is not None:
            data["title"] = title
    else:
        data = plot_data_from_figure(fig_or_data, title=title)
    body = (
        "<div class='bar'><span class='title' id='title'></span>"
        "<button id='reset' title='all data (or double-click the plot)'>Reset</button>"
        "<button id='logx' aria-pressed='false'>log x</button>"
        "<button id='logy' aria-pressed='false'>log y</button></div>"
        "<div id='plots'></div>"
        "<div class='hint'>drag: zoom to a box · shift+drag: pan · click, then wheel: zoom "
        "(alt: y only, shift: x only) · double-click: all data · hover: values · legend: hide a trace</div>"
        f"<script type='application/json' id='plot-data'>{_script_json(data)}</script>"
        f"<script>{_PLOT_JS}</script>"
    )
    return html_page(body, title=data.get("title") or "plot", css=_PLOT_CSS)


def plot_files(fig, stem, directory, png=True, html=True, title=None, dpi=100):
    """Write `fig` as '<stem>.png' (to be seen in the post) and/or
    '<stem>.html' (interactive, opened on click) in `directory`; returns
    the paths written, PNG first."""
    directory = Path(directory)
    paths = []
    if png:
        p = directory / f"{stem}.png"
        fig.savefig(p.as_posix(), dpi=dpi)
        paths.append(p)
    if html:
        p = directory / f"{stem}.html"
        p.write_text(interactive_plot_html(fig, title=title), encoding="utf-8")
        paths.append(p)
    return paths


def demo_data():
    """Two panels with shared x, error bars and a log-friendly peak: to try
    the plot without eco or matplotlib."""
    xs = [7100 + i for i in range(101)]
    peak = [1000 * math.exp(-(((x - 7150) / 8) ** 2)) + 5 for x in xs]
    ref = [500 * math.exp(-(((x - 7140) / 12) ** 2)) + 3 for x in xs]
    diode = [math.sin(x / 7) for x in xs]
    return {
        "title": "demo: energy scan (eco.utilities.elog_html.demo_data)", "sharex": True,
        "panels": [
            {"ylabel": "signal", "traces": [
                trace(xs, peak, name="sample"), trace(xs, ref, name="reference", markers=False)]},
            {"xlabel": "energy (eV)", "ylabel": "diode (V)", "traces": [
                trace(xs, diode, name="diode", yerr=[0.1] * len(xs), lines=False)]},
        ],
    }


if __name__ == "__main__":
    import sys

    out = Path(sys.argv[1] if len(sys.argv) > 1 else "elog_plot_demo.html")
    out.write_text(interactive_plot_html(demo_data()), encoding="utf-8")
    print(f"wrote {out.resolve()} -- open it in a browser")
