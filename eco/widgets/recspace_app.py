"""The full reflections app (escape's, as on Binder) linked to a recspace crystal.

``crystal.widget_reflections(h, k, l)`` opens escape's
``escape.bernina.apps.reflections.ReflectionsApp`` with ``CrystalHost``:

- it starts from the crystal: lattice, space group (and a CIF's atoms if one
  was loaded), surface normal, reference and its U, written as two
  orientation lines at the mount angles (those of the crystal's mount
  orientations, else the angles the constraints hold, e.g. chi = 90 on a
  surface diffractometer); the hkl of the call (else 0 0 0) and its energy
  (else the beamline's);
- constraints: the diffractometer's (``recspace.constraints`` and
  ``solution_ranges``) when any is held, else the setup that fits it: the
  THC's if the THC is configured, the GIC's if that is, else You-B (SD);
- the detector on the arm (from the configuration's JUNGFRAUs) and tdet as
  its distance;
- "current" buttons read the energy, the six circles, the detector and tdet;
- "write to crystal ..." lists what would change (lattice, space group, CIF
  structure, surface normal, reference, U from the app's orientations, and
  optionally the constraints) and writes only after "confirm".

The app and everything it computes are escape's; this module only maps a
crystal to the app's config and back. Without an escape that has the app
(escape-fel with ``escape.bernina.apps``), ``widget_reflections`` falls back
to eco's own browser (``eco.widgets.recspace_widget``).
"""
from __future__ import annotations

import json

import numpy as np

from eco.utilities import recspace_calc as rc

APP_TAGS = ("app 1", "app 2")    # tags of the orientations the app writes
# the app's constraint names that eco keeps (circles, virtual angles, booleans)
_BOOLS = ("a_eq_b", "bin_eq_bout", "bisect")


def app_available() -> bool:
    try:
        import escape.bernina.apps.reflections  # noqa: F401
        return True
    except Exception:
        return False


def open_app(crystal, hkl=None, energy=None, h2=None, distance=None):
    """The app linked to ``crystal`` (display ``.ui``)."""
    from escape.bernina.apps.reflections import ReflectionsApp

    return ReflectionsApp(host=CrystalHost(crystal, hkl=hkl, energy=energy, h2=h2, distance=distance))


# --- text as the app writes it ------------------------------------------------------


def _num(x) -> str:
    x = float(x) + 0.0
    return f"{x:.0f}" if abs(x - round(x)) < 1e-9 else f"{x:.10g}"


def _triple(v) -> str:
    return "(" + ",".join(_num(x) for x in v) + ")"


_WORDS = {"up": (0, 1, 0), "down": (0, -1, 0), "beam": (0, 0, 1), "x+": (1, 0, 0), "x-": (-1, 0, 0),
          "z-": (0, 0, -1)}


def _lab_text(v) -> str:
    v = np.asarray(v, float)
    v = v / np.linalg.norm(v)
    for word, w in _WORDS.items():
        if np.allclose(v, w, atol=1e-9):
            return word
    return _triple(np.round(v, 10))


# --- what the installed hardware is ---------------------------------------------------


def _jf_ids(diffractometer) -> list:
    cfg = getattr(diffractometer, "configuration", None)
    ids = []
    try:
        jfs = cfg.jfs() if hasattr(cfg, "jfs") else (cfg or {}).get("jfs", [])
        ids += [j[0] if isinstance(j, (list, tuple)) else j for j in (jfs or [])]
    except Exception:
        pass
    conv = getattr(diffractometer, "recspace_conv", None)
    for attr in ("JF_ID", "jf_id"):
        if isinstance(getattr(conv, attr, None), str):
            ids.append(getattr(conv, attr))
    return [str(i) for i in ids]


def installed_detector(diffractometer) -> str | None:
    """The DETECTOR_PRESETS name of the first JUNGFRAU of the diffractometer
    with a known layout (JF01T03, JF07T32), as mounted (not turned)."""
    from escape.bernina.diffraction import DETECTOR_PRESETS

    for jf in _jf_ids(diffractometer):
        for label in DETECTOR_PRESETS:
            if label.startswith(jf[:7]) and "turned" not in label:
                return label
    return None


def default_setup(diffractometer) -> str:
    """The constraint setup that fits the diffractometer: THC, else GIC, else You-B (SD)."""
    from eco.utilities.recspace_hklforge import _config_flag

    cfg = getattr(diffractometer, "configuration", None)
    if _config_flag(cfg, "thc"):
        return "thc"
    if _config_flag(cfg, "gic"):
        return "gic"
    return "sd"


# --- the host ----------------------------------------------------------------------------


class CrystalHost:
    """``ReflectionsHost`` for a ``RecSpaceCrystal`` (see the module docstring)."""

    def __init__(self, crystal, hkl=None, energy=None, h2=None, distance=None):
        self.crystal = crystal
        self.hkl = None if hkl is None else [float(x) for x in hkl]
        self.energy = energy
        self.h2 = None if h2 is None else [float(x) for x in h2]
        self.distance = distance
        try:
            self.title = crystal.alias.get_full_name()
        except Exception:
            self.title = str(crystal.name)
        diff = crystal.diffractometer
        self.current_parts = ("energy", "angles", "detector") + (
            ("distance",) if distance is not None or hasattr(diff, "tdet") else ())

    # --- crystal -> app

    def _held(self) -> dict:
        cons = dict(self.crystal.constraints._base_dict())
        return {k: v for k, v in cons.items() if v is not None and k not in ("h2_detector", "energy", "h2")}

    def mount(self) -> dict:
        """The sample circles the orientation lines are written at."""
        for o in self.crystal.orientations():
            if o.get("position") is not None:
                a = rc.position_to_angles(o["position"])
                return {c: float(a[c]) for c in rc.SAMPLE_CIRCLES}
        return self.crystal._mount_angles_default()

    def _directions(self, ub):
        """Two crystal directions to write the orientation lines with: the
        surface normal (else the first orientation or reflection), then the
        next one not parallel to it."""
        c = self.crystal
        cands = []
        surf = c._surface
        if surf and "hkl" in surf:
            cands.append(surf["hkl"])
        cands += [o["hkl"] for o in c.orientations()] + [r["hkl"] for r in c.reflections()]
        cands += [[0, 0, 1], [1, 0, 0], [0, 1, 0]]
        h1 = np.asarray(cands[0], float)
        q1 = ub @ h1
        for h in cands[1:]:
            q = ub @ np.asarray(h, float)
            if np.linalg.norm(np.cross(q1, q)) > 0.2 * np.linalg.norm(q1) * np.linalg.norm(q):
                return h1, np.asarray(h, float)
        raise ValueError("no second direction")       # never: one of the three axes is not parallel

    def _hkl_of(self, spec, ub):
        if not spec:
            return ""
        if "hkl" in spec:
            return _triple(spec["hkl"])
        h = np.linalg.solve(ub, np.asarray(spec["phi"], float))
        return _triple(np.round(h / np.max(np.abs(h)), 6))

    def sample(self) -> tuple:
        """(the app's sample dict, notes)."""
        c = self.crystal
        uc = c.unit_cell()
        notes = []
        sample = {f"uc_{k}": float(uc[k]) for k in ("a", "b", "c", "alpha", "beta", "gamma")}
        sample["space_group"] = uc.get("space_group") or ""
        mount = self.mount()
        sample["mount"] = " ".join(_num(mount[n]) for n in rc.SAMPLE_CIRCLES)
        try:
            ub = c._ub()
        except ValueError:
            ub = None
        if ub is None:
            oris = c.orientations()
            lines = [f"{_triple(o['hkl'])} > {_lab_text(o['xyz'])}" for o in oris[:2]]
            sample["orientations"] = "\n".join(lines) or "(0,0,1) > up\n(1,0,0) > beam"
            notes.append("no UB yet: orientations as stored" if lines else "no UB yet: example orientations")
            ub_for_vectors = rc.lattice_b(uc)
        else:
            R = rc.GEOMETRY.sample_matrix(mount)
            lines = [f"{_triple(h)} > {_lab_text(R @ ub @ h)}" for h in self._directions(ub)]
            sample["orientations"] = "\n".join(lines)
            ub_for_vectors = ub
        sample["surface_normal"] = self._hkl_of(c._surface, ub_for_vectors)
        sample["reference"] = self._hkl_of(c._reference, ub_for_vectors)
        return sample, notes

    def config(self) -> dict:
        c = self.crystal
        sample, notes = self.sample()
        cfg = {"sample": sample}
        st = c.unit_cell().get("structure")
        if st:
            cfg["structure"] = st
        h = self.hkl or [0.0, 0.0, 0.0]
        cons = dict(c.constraints._base_dict())
        h2 = self.h2 or cons.get("h2")
        cfg["hkl"] = {"h": h[0], "k": h[1], "l": h[2], "two": h2 is not None,
                      "detector": cons.get("h2_detector") or "h1"}
        if h2 is not None:
            cfg["hkl"].update(h2=float(h2[0]), k2=float(h2[1]), l2=float(h2[2]))
        try:
            cfg["energy"] = float(self.energy if self.energy is not None else c.get_energy())
        except Exception as exc:
            notes.append(f"energy not read ({exc})")
        held = self._held()
        if held:
            from escape.bernina import diffraction as dif

            cfg["angles"] = {k: float(v) for k, v in held.items() if k not in _BOOLS}
            cfg["fixed"] = {n: (n in held) for n in dif.CONSTRAINTS}
            energy = cons.get("energy")
            cfg["fixed"]["energy"] = energy is None
            filters = {n: ["", ""] for n in dif.CIRCLES + ("energy",)}
            for n, (lo, hi) in (c._solution_ranges() if c._solution_ranges is not None else {}).items():
                filters[n] = [_num(lo), _num(hi)]
            if energy is not None:
                filters["energy"] = ["" if energy[0] is None else _num(energy[0]),
                                     "" if energy[1] is None else _num(energy[1])]
            cfg["filters"] = filters
            notes.append("constraints of " + self.title.rsplit(".", 1)[0])
        else:
            cfg["preset"] = default_setup(c.diffractometer)
        tools = {}
        det = installed_detector(c.diffractometer)
        if det:
            tools["detector"] = det
        dist = self._distance()
        if dist is not None:
            tools["distance"] = dist
        if tools:
            cfg["tools"] = tools
        cfg["notes"] = notes
        return cfg

    def _distance(self):
        if self.distance is not None:
            return float(self.distance)
        tdet = getattr(self.crystal.diffractometer, "tdet", None)
        try:
            return float(tdet.get_current_value())
        except Exception:
            return None

    def current(self, parts) -> dict:
        c = self.crystal
        out = {}
        for part in parts:
            try:
                if part == "energy":
                    out[part] = float(c.get_energy())
                elif part == "angles":
                    out[part] = dict(zip(rc.POSITION_ORDER, map(float, c.get_diffractometer_angles())))
                elif part == "detector":
                    out[part] = installed_detector(c.diffractometer)
                elif part == "distance":
                    out[part] = self._distance()
            except Exception:
                out[part] = None
        return out

    # --- app -> crystal

    def _plan(self, state) -> tuple:
        """(changes as text, what to do) for a write of ``state``."""
        c = self.crystal
        uc = c.unit_cell()
        lines, todo = [], {}
        cell = {k: float(state["cell"][k]) for k in ("a", "b", "c", "alpha", "beta", "gamma")}
        diff = [k for k in cell if abs(cell[k] - float(uc[k])) > 1e-9]
        if diff:
            lines.append("lattice: " + ", ".join(f"{k} {_num(uc[k])} -> {_num(cell[k])}" for k in diff))
            todo["cell"] = cell
        sg_new = state.get("space_group")
        if sg_new:
            from eco.utilities.recspace_hklforge import _space_group_name
            sg_new = _space_group_name(sg_new)
        if (sg_new or None) != (uc.get("space_group") or None):
            lines.append(f"space group: {uc.get('space_group') or 'none'} -> {sg_new or 'none'}")
            todo["space_group"] = sg_new
        if json.dumps(state.get("structure"), sort_keys=True) != json.dumps(uc.get("structure"), sort_keys=True):
            st = state.get("structure")
            lines.append("CIF structure: " + (f"{st.get('name', '')} ({len(st.get('sites', []))} sites)"
                                              if st else "removed"))
            todo["structure"] = st
        ub_old = None
        try:
            ub_old = c._ub()
        except ValueError:
            pass
        for which, spec in (("surface", c._surface), ("reference", c._reference)):
            new = state.get(which)
            old = self._hkl_of(spec, ub_old if ub_old is not None else rc.lattice_b(uc))
            new_text = "" if new is None else _triple(new)
            if new_text != old and not (new is not None and old and np.allclose(
                    rc.parse_triple(old) or [np.nan] * 3, new, atol=1e-6)):
                name = "surface normal" if which == "surface" else "reference"
                lines.append(f"{name}: {old or 'none'} -> {new_text or 'none'}")
                todo[which] = new
        U_new = np.asarray(state["U"], float)
        U_old = np.asarray(c.u_matrix(), float) if len(c.u_matrix()) else None
        if U_old is None or not np.allclose(U_old, U_new, atol=1e-6):
            n_r = len(c.reflections())
            lines.append("U (orientation): from the app's orientations "
                         + ", ".join(f"{_triple(h)} > {_lab_text(v)}" for h, v in state["orientations"][:2])
                         + (f" at {' '.join(_num(state['mount'][n]) for n in rc.SAMPLE_CIRCLES)}"
                            if any(state["mount"].values()) else "")
                         + (f" (replaces the current U; the {n_r} stored reflection(s) stay)" if U_old is not None
                            else ""))
            todo["orientations"] = state["orientations"][:2]
        if state.get("with_constraints"):
            cons_lines, cons_todo = self._plan_constraints(state)
            lines += cons_lines
            if cons_todo is not None:
                todo["constraints"] = cons_todo
        return lines, todo

    def _plan_constraints(self, state):
        from eco.utilities.recspace_hklforge import DEFAULT_CONSTRAINTS

        c = self.crystal
        app = dict(state["constraints"])
        new = {k: None for k in DEFAULT_CONSTRAINTS}
        new["h2_detector"] = state.get("detector_policy") or "h1"
        dropped = []
        for k, v in app.items():
            if k == "energy":
                new["energy"] = [None if x is None else float(x) for x in v]
            elif k == "h2":
                new["h2"] = [float(x) for x in v]
            elif k in DEFAULT_CONSTRAINTS:
                new[k] = True if k in _BOOLS else float(v)
            else:
                dropped.append(k)
        ranges = {k: [float(lo), float(hi)] for k, (lo, hi) in state.get("ranges", {}).items()
                  if k in rc.POSITION_ORDER and lo is not None and hi is not None}
        old = dict(c.constraints._base_dict())
        old_ranges = dict(c._solution_ranges()) if c._solution_ranges is not None else {}
        fmt = lambda d: ", ".join(f"{k}={v}" for k, v in d.items()
                                  if v is not None and k != "h2_detector") or "none"
        lines = []
        same_cons = all(old.get(k) == new[k] for k in new if not (k == "h2_detector" and new["h2"] is None))
        if not same_cons:
            lines.append(f"constraints: {fmt(old)} -> {fmt(new)}")
        if {k: list(v) for k, v in old_ranges.items()} != ranges:
            f = lambda r: ", ".join(f"{k} {_num(a)}..{_num(b)}" for k, (a, b) in r.items()) or "none"
            lines.append(f"solution ranges: {f(old_ranges)} -> {f(ranges)}")
        if dropped:
            lines.append(f"not kept by recspace (only used in the app): {', '.join(dropped)}")
        if not lines:
            return lines, None
        return lines, {"constraints": new, "ranges": ranges}

    def changes(self, state) -> list:
        return self._plan(state)[0]

    def write(self, state) -> str:
        c = self.crystal
        lines, todo = self._plan(state)
        if not lines:
            return "nothing to write"
        uc = dict(c.unit_cell())
        if "cell" in todo or "space_group" in todo or "structure" in todo:
            cell = todo.get("cell") or {k: uc[k] for k in ("a", "b", "c", "alpha", "beta", "gamma")}
            new_uc = {"name": uc.get("name") or c.name, **cell}
            sg = todo["space_group"] if "space_group" in todo else uc.get("space_group")
            if sg:
                new_uc["space_group"] = sg
            st = todo["structure"] if "structure" in todo else uc.get("structure")
            if st:
                new_uc["structure"] = st
            c.unit_cell.set_target_value(new_uc).wait()
            if len(c.u_matrix()) and "orientations" not in todo:
                c._set_u(c.u_matrix(), new_uc)            # UB follows the new lattice, U stays
        if "surface" in todo:
            if todo["surface"] is None:
                c.del_surface_normal()
            else:
                c.set_surface_normal(todo["surface"])
        if "reference" in todo:
            c.set_reference(todo["reference"] if todo["reference"] is not None else [1, 0, 0])
        if "orientations" in todo:
            mount = state["mount"]
            position = (rc.angles_to_position({**{n: 0.0 for n in rc.POSITION_ORDER}, **mount})
                        if any(mount.values()) else None)
            kept = [o for o in c.orientations() if o.get("tag") not in APP_TAGS]
            new = [{"hkl": list(h), "xyz": list(v), "position": position, "tag": t}
                   for (h, v), t in zip(todo["orientations"], APP_TAGS)]
            c.orientations.set_target_value(kept + new).wait()
            idx2 = len(kept) + 1 if len(new) > 1 else None
            U, _how = rc.calc_u(c.unit_cell(), [], c.orientations(), len(kept), idx2)
            c._set_u(U)
        if "constraints" in todo:
            t = todo["constraints"]
            c.constraints._base_dict.set_target_value(t["constraints"]).wait()
            if c._solution_ranges is not None:
                c._solution_ranges.set_target_value(t["ranges"]).wait()
        return f"written to {self.title}: " + "; ".join(lines)
