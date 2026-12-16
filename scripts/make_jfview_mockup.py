"""A self-contained jfview page replaying a recorded simulated session.

    python scripts/make_jfview_mockup.py [out.html]

Runs the simulated beamline (eco.jfview.simulate) through its scan program
offline, feeds every frame through jfview's server code (accumulation, ROI
integration, history), records per position what the page would fetch, and
writes the real page with that recording and a small stand-in for the
server's /api/* inside: one HTML file, no server, works offline. Frames are
stored as 16-bit log-encoded values (relative step ~1e-4, enough for on-off).
"""

import base64
import json
import sys
import time
import types
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    import eco.detector  # noqa: F401
except Exception:
    for name in ("eco", "eco.detector", "eco.jfview"):
        pkg = types.ModuleType(name)
        pkg.__path__ = [str(ROOT / name.replace(".", "/"))]
        sys.modules[name] = pkg

from eco.jfview import assets  # noqa: E402
from eco.jfview.client import position_message  # noqa: E402
from eco.jfview.server import JFViewServer  # noqa: E402
from eco.jfview.simulate import SimBeamline  # noqa: E402

META = ('<meta name="description" content="Interactive replay of a live X-ray area-detector viewer, '
        'driven by a simulated silicon rocking scan. Shows the detector image, a 3D reciprocal-space view with stored '
        'Ewald-sphere patches and draggable hkl planes, plane cuts, gamma/delta and polar angular maps, '
        'and ROI traces with pump-probe on/off curves. Dark dashboard with a control sidebar.">')

SHIM = r"""
// --- replay: answers the page's /api/* from the recording (no server) ---
(function () {
  const R = window.JFVIEW_REPLAY; if (!R) return;
  const realFetch = window.fetch.bind(window);
  let t0 = performance.now(), speed = 1, rois = JSON.parse(JSON.stringify(R.rois)), extraV = 0;
  const idx = () => Math.min(R.positions.length - 1, Math.floor((performance.now() - t0) / 1000 * speed / R.dwell));
  const cache = new Map();
  function decode(i) {
    if (cache.has(i)) return cache.get(i);
    const P = R.positions[i], bin = atob(P.data), u = new Uint16Array(bin.length / 2);
    for (let j = 0; j < u.length; j++) u[j] = bin.charCodeAt(2 * j) | (bin.charCodeAt(2 * j + 1) << 8);
    const N = u.length / 3, out = new Float32Array(4 * N);
    for (let c = 0; c < 3; c++) { const L = Math.log1p(P.vmax[c]);
      for (let j = 0; j < N; j++) { const q = u[c * N + j]; out[(c + 1) * N + j] = q ? Math.expm1((q - 1) / 65534 * L) : NaN; } }
    out.copyWithin(0, N, 2 * N);   // "last frame" = the mean in the replay
    if (cache.size > 6) cache.delete(cache.keys().next().value);
    cache.set(i, out.buffer); return out.buffer;
  }
  const json = o => new Response(JSON.stringify(o), { headers: { "Content-Type": "application/json" } });
  window.fetch = async (url, opts) => {
    const u = new URL(url, location.href); if (!u.pathname.startsWith("/api/")) return realFetch(url, opts);
    const i = idx(), P = R.positions[i], body = opts && opts.body ? JSON.parse(opts.body) : {};
    switch (u.pathname) {
      case "/api/state": return json(Object.assign({}, P.state, { rois, config_version: P.state.config_version + extraV,
        status: Object.assign({}, P.state.status, { address: "replay of a simulated session", state: "receiving" }) }));
      case "/api/frame": return new Response(decode(i), { headers: { "X-Meta": JSON.stringify(P.meta) } });
      case "/api/trace": { const s = +(u.searchParams.get("since") || 0), pid = P.state.position.id;
        return json({ rows: R.trace.filter(r => r.i > s && r.pos <= pid), rois: Object.keys(rois) }); }
      case "/api/history": { const pid = P.state.position.id; return json({ rows: R.history.filter(r => r.pos < pid) }); }
      case "/api/roi": if (body.remove) delete rois[body.name]; else rois[body.name] = body.ranges ? { ranges: body.ranges } : [body.x1, body.x2, body.y1, body.y2];
        extraV++; return json({ ok: true, rois });
      case "/api/config": extraV++; return json({ ok: true });
      case "/api/reset": return json({ ok: true });
    }
    return json({ error: "not in the replay" });
  };
  window.addEventListener("load", () => {
    const row = document.createElement("div"); row.className = "row";
    row.innerHTML = '<span class="small" id="rpPos"></span><span style="flex:1"></span>' +
      '<label class="w">speed</label><select id="rpSpeed"><option>0.5</option><option selected>1</option><option>2</option><option>4</option></select>' +
      '<button id="rpRestart">restart</button>';
    document.querySelector("#side details").appendChild(row);
    document.getElementById("rpSpeed").onchange = e => { const i = idx(); speed = +e.target.value; t0 = performance.now() - i * R.dwell * 1000 / speed; };
    document.getElementById("rpRestart").onclick = () => { t0 = performance.now(); document.getElementById("tClear").click();
      ST.trace = []; ST.traceSince = 0; ST.angForget = 0; };
    setInterval(() => { document.getElementById("rpPos").textContent = `replay: position ${idx() + 1} / ${R.positions.length}`; }, 300);
  });
})();
"""


def encode(arr):
    vmax, chans = [], []
    for c in arr:
        m = float(np.nanmax(c)) if np.isfinite(c).any() else 1.0
        m = max(m, 1e-6)
        vmax.append(m)
        q = np.zeros(c.shape, np.uint16)
        f = np.isfinite(c)
        q[f] = 1 + np.round(np.log1p(np.clip(c[f], 0, None)) / np.log1p(m) * 65534).astype(np.uint16)
        chans.append(q)
    return vmax, base64.b64encode(np.stack(chans).astype("<u2").tobytes()).decode()


def record(frames_per_position=12, dwell=1.4):
    sim = SimBeamline(shape=(514, 514), distance=60.0, mosaic=0.008)
    srv = JFViewServer(geometry=sim.geometry, rois={"center": (232, 282, 232, 282)}, bin=6, title="jfview mock-up (replay of a simulated Si scan)")
    program = sim.default_program()
    positions, pulse = [], 1000
    t = time.time()
    for i, (angles, _dwell, label) in enumerate(program):
        sim.move(**angles)
        srv.set_position(position_message(angles, sim.energy, sim.ub, {"step": i}, "sim_si"))
        for f in range(frames_per_position):
            pulse += 10
            laser = f % 2 == 0
            srv.process({"pulse_id": pulse, "laser_on": laser}, None, img=sim.frame(laser))
        arr, n, version = srv.acc.frame()
        vmax, data = encode(arr[1:])   # mean, on, off (the replay shows the mean as "last frame")
        st = json.loads(json.dumps(srv.state(), default=float))
        st["status"].update(rate=20.0, received=srv.n_processed)
        positions.append({"state": st, "meta": {"shape": list(arr.shape), "n": n, "version": version, "bin": srv.acc.binner.b,
                                                "full_shape": list(srv.full_shape), "position": srv.position["id"]},
                          "vmax": vmax, "data": data, "label": label})
        print(f"\r{i + 1}/{len(program)} {label}   ", end="", flush=True)
    srv._finish_position()
    print(f"\nrecorded {len(positions)} positions in {time.time() - t:.0f} s")
    trace = [json.loads(json.dumps(r, default=float)) for r in srv.trace]
    return {"positions": positions, "trace": trace, "history": json.loads(json.dumps(srv.history, default=float)),
            "rois": srv.roi_specs(), "dwell": dwell}, srv


def main(out="jfview_mockup.html"):
    rec, srv = record()
    cfg = {"title": srv.title, "planes": [[[1, 1, 0], [0, 0, 1], [1, -1, 0], "HH L", 0], [[1, 0, 0], [0, 1, 0], [0, 0, 1], "H K", 0]]}
    html = assets.page_html(cfg)
    html = html.replace("<title>jfview</title>", "<title>jfview mock-up</title>\n" + META, 1)
    html = html.replace("window.JFVIEW = ", "window.JFVIEW_REPLAY = " + json.dumps(rec, separators=(",", ":")) + ";\n" + SHIM + "\nwindow.JFVIEW = ", 1)
    Path(out).write_text(html)
    print(f"wrote {out} ({len(html) / 1e6:.1f} MB)")


if __name__ == "__main__":
    main(*sys.argv[1:])
