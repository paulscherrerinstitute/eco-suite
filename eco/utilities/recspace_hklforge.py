"""RecSpace: the hklforge-based successor of the diffcalc objects.

``gps.recspace``, ``xrd.recspace``, ``rob.recspace`` and the namespace-level
``recspace`` run in parallel to the existing ``diffcalc`` objects
(``eco.utilities.recspace.Crystals``) and have the same interface:
``create_crystal``/``activate_crystal``/..., and per crystal ``h``, ``k``,
``l``, ``hkl`` adjustables, ``add_reflection``, ``add_orientation``,
``calc_ub``, ``refine_ub``, ``fit_ub``, ``calc_angles``,
``calc_angles_unique``, ``calc_hkl``, ``widget_geom`` ...

What is new over diffcalc:

- **Two reflections as constraint**: ``constraints.h2 = [h, k, l]`` keeps a
  second reflection in Bragg condition while moving ``hkl``;
  ``constraints.h2_detector`` puts the detector on the first reflection
  ("h1") or between both ("between"). ``calc_angles_two(hkl1, hkl2)`` does
  the same without touching the stored constraints, and ``spots()`` tells
  how far apart the two spots are and the largest detector distance that
  keeps both on the detector.
- **The energy as a constraint**: ``constraints.energy`` is normally None,
  the mono/machine energy (``get_energy``). ``constraints.energy([lo, hi])``
  (eV, either may be None) lets it vary instead (escape-fel >= 0.3.5,
  hklforge >= 0.2.2): one more angle has to be held, and every solution of
  ``calc_angles`` has its own energy. Moves (``hkl``, ``h``, ``k``, ``l``)
  refuse while it is free - they never change the photon energy.
- Every branch, exactly (hklforge), also for modes diffcalc lacks
  (naz with two sample circles) or gets wrong (bisect/omega).
- The surface normal is a property of the crystal of its own
  (``set_surface_normal``), independent of the orientations that define
  how the crystal is mounted; diffcalc's tools took the first orientation
  for it. The reference vector can be set too (``set_reference``).
- Solutions whose angles are only out of the motor limits by a 360 degree
  representation are mapped into them instead of being rejected.
- ``widget_reflections()``: an interactive solution browser with the 3D
  view, inline in Jupyter and as a page in the browser from a terminal.

Crystals live in their own files (``CONFIG_DIR``), so RecSpace never
changes what ``diffcalc`` uses; ``import_from_diffcalc()`` copies diffcalc's
crystals over. The calculations themselves are in
``eco.utilities.recspace_calc``.
"""

import logging
import os
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from eco.elements.adj_obj import AdjustableObject
from eco.elements.adjustable import AdjustableFS, AdjustableVirtual, DummyAdjustable
from eco.elements.assembly import Assembly, FailedComponent
from eco.elements.detector import DetectorVirtual
from eco.utilities import recspace_calc as rc

logger = logging.getLogger(__name__)

CONFIG_DIR = "/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/recspace"
DIFFCALC_CRYSTAL_DIR = "/sf/bernina/code/gac-bernina/eco_cnf_bernina/configuration/crystals"
YOU_GEOMETRY_PNG = f"{DIFFCALC_CRYSTAL_DIR}/you_diffractometer.png"
ENERGY_PV = "SAROP21-ARAMIS:ENERGY"

# diffcalc's constraint keys (same order as eco's diffcalc objects), plus the
# two-reflection mode
DEFAULT_CONSTRAINTS = {
    "mu": None,
    "eta": None,
    "chi": None,
    "phi": None,
    "delta": None,
    "gamma": None,
    "a_eq_b": None,
    "bin_eq_bout": None,
    "betain": None,
    "betaout": None,
    "qaz": None,
    "naz": None,
    "alpha": None,
    "beta": None,
    "bisect": None,
    "psi": None,
    "omega": None,
    "energy": None,          # None: held at the mono/machine energy; [lo, hi] eV: free within these
    "h2": None,
    "h2_detector": "h1",
}


def _energy_limits(val):
    """The energy constraint as stored: None (held) or [lo, hi] eV (either None)."""
    if val is None:
        return None
    try:
        lo, hi = val
    except (TypeError, ValueError):
        raise ValueError(f"energy: None (held at the beamline energy) or [lo, hi] in eV to let it vary, "
                         f"not {val!r}") from None
    return [None if lo is None else float(lo), None if hi is None else float(hi)]


def _held_and_energy(cons):
    """(held constraints without the energy, the energy limits or None)."""
    held = {k: v for k, v in cons.items() if v is not None and k not in ("h2_detector", "energy")}
    return held, _energy_limits(cons.get("energy"))
# Bernina setups, from bernina-scripts' apps/bernina_parameters (the presets
# of the diffraction reflections app; "gam" there is "gamma" here). "ranges"
# narrow the solutions a move may choose from, on top of the motor limits;
# the app's ranges on fixed angles are left out (redundant, and HGeom's chi
# 0..0 contradicts its chi = 90). User presets: <config_dir>/constraint_presets.json.
CONSTRAINT_PRESETS = {
    "sd": {
        "description": "SD: surface diffractometer (You-B), phi axis horizontal (x-)",
        "constraints": {"mu": 0.0, "eta": 0.0, "chi": 0.0},
        "ranges": {"gamma": [-150.0, 10.0], "delta": [-10.0, 120.0]},
    },
    "sd_horizontal": {
        "description": "SD: surface diffractometer (You-B), chi = 90: phi axis vertical (y-)",
        "constraints": {"mu": 0.0, "eta": 0.0, "chi": 90.0},
        "ranges": {"gamma": [-150.0, 10.0], "delta": [-10.0, 120.0]},
    },
    "sd_vertical_elbow_down": {
        "description": "SD: surface diffractometer (You-B), eta = -90 (elbow down), phi axis horizontal (x-)",
        "constraints": {"mu": 0.0, "eta": -90.0, "chi": 0.0},
        "ranges": {"gamma": [-150.0, 10.0], "delta": [-10.0, 120.0]},
    },
    "sd_vertical_elbow_up": {
        "description": "SD: surface diffractometer (You-B), eta = +90 (elbow up), phi axis horizontal (x-)",
        "constraints": {"mu": 0.0, "eta": 90.0, "chi": 0.0},
        "ranges": {"gamma": [-150.0, 10.0], "delta": [-10.0, 120.0]},
    },
    "gic": {
        "description": "GIC chamber, phi axis horizontal (x-)",
        "constraints": {"mu": 0.0, "eta": 0.0, "chi": 0.0},
        "ranges": {"gamma": [-150.0, 10.0], "delta": [-10.0, 120.0]},
    },
    "thc": {
        "description": "THC chamber, chi = 90 and phi = 0, eta free",
        "constraints": {"mu": 0.0, "chi": 90.0, "phi": 0.0},
        "ranges": {"delta": [45.0, 122.0]},
    },
}

# per-crystal files; the diffcalc objects use the same names minus "vectors"
CRYSTAL_FILES = ("unit_cell", "u_matrix", "ub_matrix", "orientations", "reflections", "vectors", "frame")
DIFFCALC_FILES = ("unit_cell", "u_matrix", "ub_matrix", "orientations", "reflections")

_NAME_SPECIALS = "'\". /()[]{}|-*+"


def _space_group_name(space_group) -> str:
    """A space group as hklforge names it (raises for an unknown one)."""
    from hklforge.crystal.spacegroups import SpaceGroup
    text = str(space_group).strip()
    try:
        return SpaceGroup(text).name
    except ValueError:
        return SpaceGroup(text.replace("_", "")).name      # "P6_3/mmc" -> "P63/mmc"


def _config_flag(cfg, key, default=False):
    """A diffractometer configuration flag, whether the configuration is an
    AdjustableObject (``cfg.kappa()``), a dict or a plain list of names (the
    robot sets ``["robot", <goniometer>]``)."""
    if cfg is None:
        return default
    if isinstance(cfg, (list, tuple, set)):
        return key in cfg
    if isinstance(cfg, dict):
        return bool(cfg.get(key, default))
    flag = getattr(cfg, key, None)
    if flag is None:
        return default
    try:
        return bool(flag() if callable(flag) else flag)
    except Exception:
        return default


class _DummyYou(Assembly):
    """Six dummy circles, for a RecSpace without a real diffractometer."""

    def __init__(self, name=None):
        super().__init__(name=name)
        self.configuration = {"thc": False, "robot": False, "kappa": False}
        for adj in ["gamma", "mu", "delta", "eta", "chi", "phi"]:
            self._append(
                DummyAdjustable,
                name=adj,
                is_setting=True,
                is_display=True,
                limits=[-180, 180],
            )


_dummy = None


def diffractometer_dummy():
    global _dummy
    if _dummy is None:
        _dummy = _DummyYou(name="dummy")
    return _dummy


def _read_fs_value(path):
    import json

    with open(path) as f:
        return json.load(f)["value"]


def constraint_presets(config_dir):
    """The built-in ``CONSTRAINT_PRESETS`` and the user setups stored in
    ``<config_dir>/constraint_presets.json``, which override them."""
    path = Path(config_dir) / "constraint_presets.json"
    return {**CONSTRAINT_PRESETS, **(_read_fs_value(path) if path.exists() else {})}


# the lab frame a crystal's matrices and vectors are stored in
LAB_FRAME = {"beam": list(rc.BEAM), "up": list(rc.UP)}
# diffcalc's, and that of RecSpace crystals stored before the frame was recorded
YOU_FRAME = {"beam": list(rc.YOU_BEAM), "up": list(rc.YOU_UP)}


def _bring_into_lab_frame(config_dir, name):
    """Turn a stored crystal into LAB_FRAME if it was stored in another frame
    (no ``_frame`` file: written before the frame was recorded, i.e. in the
    You frame), and record the frame."""
    config_dir = Path(config_dir)
    frame_path = config_dir / f"{name}_frame.json"
    existing = [k for k in ("u_matrix", "ub_matrix", "orientations", "vectors")
                if (config_dir / f"{name}_{k}.json").exists()]
    stored = _read_fs_value(frame_path) if frame_path.exists() else (YOU_FRAME if existing else LAB_FRAME)
    if stored != LAB_FRAME:
        M = rc.frame_rotation(stored["beam"], stored["up"])
        values = rc.turn_crystal_data({k: _read_fs_value(config_dir / f"{name}_{k}.json") for k in existing}, M)
        for k, v in values.items():
            AdjustableFS(config_dir / f"{name}_{k}.json", default_value=v).set_target_value(v).wait()
        print(f"Crystal {name}: turned from the frame beam {stored['beam']}, up {stored['up']} "
              f"into beam {LAB_FRAME['beam']}, up {LAB_FRAME['up']}")
    if not frame_path.exists() or stored != LAB_FRAME:
        AdjustableFS(frame_path, default_value=LAB_FRAME).set_target_value(LAB_FRAME).wait()


class RecSpace(Assembly):
    """Crystals for one diffractometer: (h, k, l) <-> diffractometer angles.

    The hklforge-based successor of the ``diffcalc`` object next to it, with
    the same interface; see the module docstring for what is new. Each
    crystal is an attribute (``xrd.recspace.si``) with its own UB matrix and
    ``h``, ``k``, ``l``, ``hkl`` adjustables; the constraints are shared by
    all crystals of this diffractometer. Lattice in angstrom and degrees,
    energies in eV.

    A crystal's orientation is always given as it lies with all
    diffractometer angles at 0, in the SwissFEL/Bernina lab frame;
    ``xrd.recspace.frame()`` prints it::

        x+   left, looking along the beam
        y+   up
        z+   along the incoming X-ray beam
        last sample rotation phi: axis along x-

    A position is reached from all angles 0 by turning phi, then chi, eta
    and mu, each about its axis at all angles 0 (the innermost circle turns
    the crystal first).

    Two kinds of direction appear, and they are not interchangeable:

    - in the crystal: Miller indices h k l, the normal of the lattice planes
      (hkl), i.e. a reciprocal-lattice direction: [0, 0, 1] or "(001)";
    - in the lab: an axis ("x+", "y-"), "beam", "up", "down", a circle
      ("phi", "-phi": along its rotation axis) or 3 numbers.

    An orientation pairs one of each: "crystal (001) points along lab x+".

    Create a crystal -- one of three ways:

    1. Interactively::

           xrd.recspace.create_crystal()

       asks for a name, the lattice, the surface normal (h k l, or none),
       then two crystal directions (h k l) and where each points in the lab
       with all angles at 0 (e.g. "x+", "beam"). The first is matched
       exactly, the second only fixes the rotation about the first. That
       gives a nominal UB: the crystal mounted as designed.

    2. The same as a script, here Si with a (001) surface, mounted with
       (001) along x+ and (110) along the beam::

           si = xrd.recspace.create_crystal(
               "si", unit_cell=dict(a=5.431, b=5.431, c=5.431, alpha=90, beta=90, gamma=90))
           si.set_surface_normal([0, 0, 1])
           si.add_orientation([0, 0, 1], "x+", tag="mount 1")
           si.add_orientation([1, 1, 0], "beam", tag="mount 2")
           si.calc_ub()

    The surface normal and the orientations are independent: the surface
    normal says which lattice planes form the sample surface (behind
    betain, betaout, bin_eq_bout: grazing incidence and exit), the
    orientations how the crystal is mounted. Often a mounting direction is
    the surface normal, but it does not have to be (another face up, a
    miscut: give non-integer h k l, or the normal as a lab direction).

    3. From the crystals the diffcalc object already knows::

           xrd.recspace.diffcalc_crystals()        # what there is
           xrd.recspace.import_from_diffcalc("si")  # None: all of them

    Then replace the nominal orientation by measured reflections: drive to a
    Bragg peak and ``si.add_reflection(h, k, l)`` stores it with the current
    angles and energy. With one reflection,
    ``si.calc_ub(0, "mount 1")`` combines it with the first nominal
    direction; with two, ``si.calc_ub()``; with three or more, ``si.fit_ub()``.
    Two references must not be parallel (e.g. (004) with a nominal (001)),
    three for a fit not in one plane. ``si.summary()`` shows the
    result, ``si.calc_hkl()`` should then read the peak's hkl.

    Constraints -- fix three. A stored Bernina setup (sd = surface diffractometer
    horizontal/vertical, GIC, THC; the list and a choice without argument)::

        xrd.recspace.set_constraints()
        xrd.recspace.set_constraints("thc")

    or exactly three angles, everything else released::

        xrd.recspace.set_constraints(mu=0, gamma=0, chi=90)

    or one at a time, ``xrd.recspace.constraints.chi(90)``, released with
    ``constraints.chi.set_target_value(None)`` (calling it with None reads it).
    A setup may also restrict which solution a move picks
    (``solution_ranges``, e.g. delta 45..122 for the THC).

    A second reflection kept in Bragg condition takes the place of one of
    them: ``constraints.chi.set_target_value(None)``, ``constraints.h2([2, 2, 0])``.

    Use it::

        si.calc_angles(1, 1, 1)        # every solution, limits ignored
        si.calc_angles_unique(1, 1, 1) # the one inside the motor limits
        si.hkl.mv([1, 1, 1])           # move there
        si.widget_reflections(1, 1, 1) # browse the solutions in 3D

    Managing crystals: ``crystals`` (this diffractometer's),
    ``activate_crystal`` (one of another diffractometer, or deactivated),
    ``deactivate_crystal``, ``delete_crystal``. Constraints from diffcalc:
    ``import_constraints_from_diffcalc()``; own setups: ``store_constraint_preset``. More in docs/recspace.md.
    """

    def __init__(self, diffractometer_you=None, name=None, config_dir=None, energy_source=None):
        super().__init__(name=name)
        self.diffractometer = diffractometer_you or diffractometer_dummy()
        self.config_dir = Path(config_dir or CONFIG_DIR)
        self._energy_source = energy_source
        self._append(
            AdjustableFS,
            self.config_dir / f"{name}_list.json",
            name="_crystal_list",
            default_value={},
            is_setting=True,
        )
        self._append(
            AdjustableFS,
            self.config_dir / f"{name}_constraints.json",
            name="_constraints",
            default_value=DEFAULT_CONSTRAINTS,
            is_setting=True,
            is_display=False,
        )
        cons = self._constraints()
        missing = {k: v for k, v in DEFAULT_CONSTRAINTS.items() if k not in cons}
        if missing:
            self._constraints.set_target_value({**cons, **missing}).wait()
        self._append(
            AdjustableObject,
            self._constraints,
            name="constraints",
            is_setting=False,
            is_display="recursive",
        )
        self._append(
            AdjustableFS,
            self.config_dir / f"{name}_solution_ranges.json",
            name="solution_ranges",
            default_value={},
            is_setting=True,
            is_display=True,
        )
        for key, meta in self._crystal_list().items():
            if self.diffractometer.name in meta:
                self._append_crystal(key, is_setting=False, is_display=True)

    def frame(self):
        """Print the diffractometer frame that crystal directions refer to."""
        print(rc.frame_description())

    @property
    def crystals(self):
        """Names of the crystals active on this diffractometer."""
        return [k for k, meta in self._crystal_list().items() if self.diffractometer.name in meta]

    def _append_crystal(self, name, is_setting=True, is_display=False):
        self._append(
            RecSpaceCrystal,
            diffractometer_you=self.diffractometer,
            constraints=self.constraints,
            solution_ranges=self.solution_ranges,
            config_dir=self.config_dir,
            energy_source=self._energy_source,
            name=name,
            is_setting=is_setting,
            is_display=is_display,
        )
        return self.__dict__[name]

    def _register(self, name):
        crystals = self._crystal_list()
        meta = crystals.get(name, [str(datetime.now())])
        if self.diffractometer.name not in meta:
            meta = meta + [self.diffractometer.name]
        crystals[name] = meta
        self._crystal_list.set_target_value(crystals).wait()

    def _ask_name(self):
        while True:
            name = input("Please choose a name for your crystal (no spaces or other special characters):")
            bad = [s for s in _NAME_SPECIALS if s in name]
            if name == "":
                print("Name cannot be empty.")
            elif bad:
                print(f"Special character(s) {bad} in name not allowed.")
            elif name in self._crystal_list():
                print(f"Name {name} already exists.")
            elif not name.isidentifier():
                print(f"{name} is not a valid python name.")
            else:
                return name

    def _choose(self, names, what):
        if not names:
            print(f"No crystal to {what}.")
            return None
        msg = f"Select the crystal to {what}:\nq) quit\n"
        msg += "".join(f"{i:2}) {n:15}\n" for i, n in enumerate(names)) + "Your choice: "
        while True:
            idx = input(msg)
            if idx == "q":
                return None
            try:
                return names[int(idx)]
            except (ValueError, IndexError):
                continue

    def create_crystal(self, name=None, unit_cell=None, space_group=None, cif=None):
        """Create a new crystal on this diffractometer and return it.

        Without ``unit_cell`` everything is asked interactively (``new_ub``):
        name, lattice, surface normal and two mounting directions, and a
        nominal UB is calculated. With ``unit_cell=dict(a=.., b=.., c=.., alpha=..,
        beta=.., gamma=..)`` (angstrom, degrees) only the lattice is set; add
        orientations or reflections and run ``calc_ub()`` next. The new
        crystal is then ``self.<name>``. See ``RecSpace`` for an example.
        ``space_group`` (optional, e.g. "Fd-3m"): see ``set_space_group``.
        ``cif``: a CIF file for lattice, space group and atoms instead
        (``load_cif``); without ``unit_cell`` the rest is still asked.
        """
        if name is None:
            name = self._ask_name()
        elif name in self._crystal_list():
            raise ValueError(f"Crystal {name} already exists, use activate_crystal('{name}').")
        crystal = self._append_crystal(name)
        self._register(name)
        if cif is not None:
            crystal.load_cif(cif)
        if unit_cell is None:
            crystal.new_ub(cif=cif)
        else:
            crystal.set_unit_cell(unit_cell.get("name", name), **{k: v for k, v in unit_cell.items() if k != "name"})
        if space_group is not None:
            crystal.set_space_group(space_group)
        return crystal

    def delete_crystal(self, name=None):
        """Delete crystal with a given name, deletes also the files."""
        names = list(self._crystal_list().keys())
        if name is None:
            name = self._choose(names, "delete")
            if name is None:
                return
        elif name not in names:
            print(f"Crystal {name} has not been defined.")
            return
        sure = input(f"are you sure you want to permanently remove the crystal {name} and its UB matrix and memories (y/n)? ")
        if sure != "y":
            print(f"Aborted deletion of crystal {name}.")
            return
        if name in self.crystals:
            self.deactivate_crystal(name=name)
        crystals = self._crystal_list()
        crystals.pop(name)
        self._crystal_list.set_target_value(crystals).wait()
        for a in CRYSTAL_FILES:
            path = self.config_dir / f"{name}_{a}.json"
            if path.exists():
                os.remove(path)
        print(f"Deleted crystal {name}.")

    def activate_crystal(self, name=None):
        crystals = self._crystal_list()
        inactive = [k for k in crystals if k not in self.crystals]
        if name is None:
            name = self._choose(inactive, "activate")
            if name is None:
                return
        elif name in self.crystals:
            print(f"Crystal {name} is already active. Use {self.name}.{name} to start calculations.")
            return
        elif name not in inactive:
            print(f"Crystal {name} has not been defined yet. Use {self.name}.create_crystal() "
                  f"or {self.name}.import_from_diffcalc() to create one.")
            return
        self._append_crystal(name)
        self._register(name)
        print(f"Activated crystal: {name}")

    def deactivate_crystal(self, name=None):
        if name is None:
            name = self._choose(self.crystals, "deactivate")
            if name is None:
                return
        elif name not in self.crystals:
            print(f"Crystal {name} is not active.")
            return
        crystals = self._crystal_list()
        crystals[name] = [m for m in crystals[name] if m != self.diffractometer.name]
        self._crystal_list.set_target_value(crystals).wait()
        removed = self.__dict__.pop(name)
        self.alias.pop_object(removed.alias)
        print(f"Deactivated crystal: {name}")

    # --- taking over diffcalc's crystals ---------------------------------------

    def diffcalc_crystals(self, source_dir=None, list_name="diffcalc"):
        """{name: meta} of the crystals the diffcalc objects know."""
        path = Path(source_dir or DIFFCALC_CRYSTAL_DIR) / f"{list_name}_list.json"
        return _read_fs_value(path) if path.exists() else {}

    def import_from_diffcalc(self, name=None, new_name=None, source_dir=None, activate=True, overwrite=False):
        """Copy a crystal of the diffcalc objects (unit cell, U, UB,
        orientations, reflections) into RecSpace. ``name=None`` imports all of
        them. The diffcalc files are only read. Returns the imported names."""
        src = Path(source_dir or DIFFCALC_CRYSTAL_DIR)
        if name is None:
            names = list(self.diffcalc_crystals(src)) or sorted(
                p.name[: -len("_unit_cell.json")] for p in src.glob("*_unit_cell.json"))
            done = []
            for n in names:
                try:
                    done += self.import_from_diffcalc(n, source_dir=src, activate=activate, overwrite=overwrite)
                except Exception as e:
                    print(f"{n}: not imported ({e})")
            return done
        new_name = new_name or name
        if new_name in self._crystal_list() and not overwrite:
            raise ValueError(f"RecSpace crystal {new_name} exists already (overwrite=True replaces it).")
        values = {}
        for a in DIFFCALC_FILES:
            path = src / f"{name}_{a}.json"
            if not path.exists():
                raise FileNotFoundError(path)
            values[a] = _read_fs_value(path)
        values = rc.turn_crystal_data(values, rc.YOU_TO_LAB)
        # the surface normal diffcalc's wrapper always used, so betain/betaout
        # mean what they meant there; set_surface_normal replaces it
        values["vectors"] = {"reference": dict(rc.DEFAULT_REFERENCE), "surface": dict(rc.DEFAULT_SURFACE)}
        values["frame"] = LAB_FRAME
        for a, v in values.items():
            AdjustableFS(self.config_dir / f"{new_name}_{a}.json", default_value=v).set_target_value(v).wait()
        crystals = self._crystal_list()
        crystals[new_name] = [str(datetime.now())]
        self._crystal_list.set_target_value(crystals).wait()
        if new_name in self.__dict__:
            removed = self.__dict__.pop(new_name)
            self.alias.pop_object(removed.alias)
        if activate:
            self._append_crystal(new_name)
            self._register(new_name)
        print(f"Imported diffcalc crystal {name} as {self.name}.{new_name}")
        return [new_name]

    def import_constraints_from_diffcalc(self, list_name="diffcalc", source_dir=None):
        """Take over the diffcalc object's current constraints."""
        path = Path(source_dir or DIFFCALC_CRYSTAL_DIR) / f"{list_name}_constraints.json"
        cons = {**DEFAULT_CONSTRAINTS, **_read_fs_value(path)}
        self._constraints.set_target_value(cons).wait()
        return cons

    # --- constraint presets -----------------------------------------------------

    def _preset_file(self):
        return self.config_dir / "constraint_presets.json"

    def constraint_presets(self):
        """The stored setups for ``set_constraints``: the built-in Bernina ones
        (``CONSTRAINT_PRESETS``) and those stored with
        ``store_constraint_preset`` (shared by all diffractometers)."""
        return constraint_presets(self.config_dir)

    def _describe_preset(self, name, preset):
        cons = ", ".join(f"{k}={v:g}" if isinstance(v, (int, float)) and not isinstance(v, bool) else f"{k}={v}"
                         for k, v in preset["constraints"].items())
        ranges = ", ".join(f"{k} {lo:g}..{hi:g}" for k, (lo, hi) in (preset.get("ranges") or {}).items())
        line = f"{name:28} {cons}"
        if ranges:
            line += f"; ranges {ranges}"
        return line + f"\n{'':28} {preset.get('description', '')}"

    def set_constraints(self, preset=None, ranges=True, **fixed):
        """Set all constraints at once: from a stored setup, or exactly the
        angles given. Everything not set is released, including ``h2``.

        Without arguments it lists the stored setups and asks::

            xrd.recspace.set_constraints()
            xrd.recspace.set_constraints("sd_horizontal")   # mu=0, eta=0, chi=90
            xrd.recspace.set_constraints(mu=0, gamma=0, chi=90)  # these three, the rest free

        Three are needed for a finite set of solutions: sample circles,
        detector circles or virtual angles (qaz, naz, alpha, beta, psi,
        betain, betaout, ...), see ``constraints``. The energy is held at the
        beamline energy unless ``energy=[lo, hi]`` (eV) lets it vary; then
        four are needed (and moves are refused, see ``constraints.energy``). ``constraint_presets()``
        lists the setups, ``store_constraint_preset`` adds one.

        ``ranges`` restricts which solution a move (``hkl.mv``,
        ``calc_angles_unique``) may choose, on top of the motor limits:
        True takes the setup's ranges (e.g. delta 45..122 for the THC), a
        dict sets them, e.g. ``ranges=dict(delta=(-10, 120))``, False or {}
        clears them. They are kept in ``solution_ranges``; ``calc_angles``
        still shows every solution.
        """
        if preset is None and not fixed:
            names = list(self.constraint_presets())
            print("Stored constraint setups:")
            for i, n in enumerate(names):
                print(f"{i:2}) " + self._describe_preset(n, self.constraint_presets()[n]).replace("\n", "\n    "))
            choice = input("Your choice (number or name, q to quit): ").strip()
            if choice in ("", "q"):
                return None
            preset = names[int(choice)] if choice.isdigit() and int(choice) < len(names) else choice
        if preset is not None:
            presets = self.constraint_presets()
            if preset not in presets:
                raise KeyError(f"No constraint setup {preset!r}; there are: {', '.join(presets)}")
            fixed = {**presets[preset]["constraints"], **fixed}
            if ranges is True:
                ranges = presets[preset].get("ranges") or {}
        unknown = [k for k in fixed if k not in DEFAULT_CONSTRAINTS]
        if unknown:
            raise KeyError(f"Unknown constraint(s) {unknown}; possible: {', '.join(DEFAULT_CONSTRAINTS)}")
        if not isinstance(ranges, dict):
            ranges = {}
        bad = [k for k in ranges if k not in rc.POSITION_ORDER]
        if bad:
            raise KeyError(f"Ranges only for the circles {', '.join(rc.POSITION_ORDER)}, not {bad}")
        cons = {k: None for k in DEFAULT_CONSTRAINTS}
        cons["h2_detector"] = self._constraints().get("h2_detector") or "h1"
        cons.update(fixed)
        cons["energy"] = _energy_limits(cons.get("energy"))
        self._constraints.set_target_value(cons).wait()
        self.solution_ranges.set_target_value({k: [float(lo), float(hi)] for k, (lo, hi) in ranges.items()}).wait()
        held, free = _held_and_energy(cons)
        print(f"constraints: {', '.join(f'{k}={v}' for k, v in held.items())}"
              + (f", energy free in {free[0]}..{free[1]} eV" if free else "")
              + (f" (setup {preset})" if preset else ""))
        if self.solution_ranges():
            print("solution ranges: " + ", ".join(f"{k} {lo:g}..{hi:g}" for k, (lo, hi) in self.solution_ranges().items()))
        need = 3 + (free is not None)
        if len(held) != need:
            print(f"Note: {len(held)} constraints held; the solver needs {need} (a second reflection h2 "
                  "counts as one" + ("; one more because the energy is free" if free else "") + ").")
        return {**held, "energy": free} if free else held

    def store_constraint_preset(self, name, description=""):
        """Store the current constraints and solution ranges as a setup for
        ``set_constraints(name)``, in the config directory (shared by all
        diffractometers; a built-in name is overridden)."""
        cons = {k: v for k, v in self._constraints().items() if v is not None and k != "h2_detector"}
        user = _read_fs_value(self._preset_file()) if self._preset_file().exists() else {}
        user[name] = {"description": description, "constraints": cons, "ranges": dict(self.solution_ranges())}
        AdjustableFS(self._preset_file(), default_value={}).set_target_value(user).wait()
        return user[name]


class RecSpaceCrystal(Assembly):
    """One crystal on one diffractometer: UB matrix, reference data and the
    h, k, l adjustables. Interface as ``eco.utilities.recspace.DiffGeometryYou``.

    Orientation (UB), with directions in the lab frame at all angles 0
    (``frame()``: z+ along the beam, y+ up, x+ = y x z, left looking along
    the beam; the phi axis is x- at chi = 0, y- at chi = 90) or at given
    mount angles (``add_orientation(..., position=...)``; ``new_ub()`` asks
    for them, default the constrained values, e.g. chi = 90):

    - ``set_surface_normal(hkl)``: which lattice planes form the surface
      (for betain, betaout, bin_eq_bout), independent of the orientations
    - ``add_orientation(hkl, xyz)``: a nominal direction of the mount, e.g.
      ``add_orientation([0, 0, 1], "x+")``
    - ``add_reflection(h, k, l)``: a measured peak at the current angles and
      energy (or give ``mu=..., ..., energy=...``)
    - ``calc_ub()``: from reflections 0 and 1 (an index falls back to the
      orientation with that index; a string is a tag, so
      ``calc_ub(0, "mount 1")`` mixes both); ``fit_ub()``: from 3 or
      more reflections; ``refine_ub(hkl)``: lattice and/or U from one peak
    - ``set_unit_cell``, ``set_space_group``, ``set_reference``, ``summary()``

    Calculating and moving: ``h``, ``k``, ``l``, ``hkl`` (adjustables),
    ``calc_angles``, ``calc_angles_two``, ``calc_angles_unique``,
    ``calc_hkl``, ``pseudo_angles``, ``spots``. Viewing: ``widget_reflections``,
    ``widget_geom``.
    """

    def __init__(self, diffractometer_you=None, constraints=None, name=None, config_dir=None, energy_source=None,
                 solution_ranges=None):
        super().__init__(name=name)
        self.config_dir = Path(config_dir or CONFIG_DIR)
        self._energy_source = energy_source
        self._solution_ranges = solution_ranges
        _bring_into_lab_frame(self.config_dir, name)
        files = {
            "unit_cell": ({"name": "", "a": 1, "b": 1, "c": 1, "alpha": 90, "beta": 90, "gamma": 90}, True),
            "u_matrix": ([], False),
            "ub_matrix": ([], False),
            "orientations": ([], True),
            "reflections": ([], True),
            "vectors": ({"reference": dict(rc.DEFAULT_REFERENCE)}, False),
        }
        for fname, (default, display) in files.items():
            self._append(
                AdjustableFS,
                self.config_dir / f"{name}_{fname}.json",
                name=fname,
                default_value=default,
                is_setting=True,
                is_display=display,
            )
        self.diffractometer = diffractometer_you
        self.constraints = constraints
        cfg = getattr(self.diffractometer, "configuration", None)
        self._kappa = _config_flag(cfg, "kappa")
        adjs = ["gamma", "mu", "delta", "eta_kap", "kappa", "phi_kap"] if self._kappa else [
            "gamma", "mu", "delta", "eta", "chi", "phi"]

        adjustables_dict = dict(self.diffractometer.__dict__)

        ### use robot motors if robot is in config (and the robot is wired up)
        if _config_flag(cfg, "robot") and hasattr(self.diffractometer, "gamma_robot"):
            self._append(
                AdjustableFS,
                self.config_dir / "move_robot.json",
                name="move_robot",
                default_value=True,
                is_setting=False,
            )

            def rob_set(a):
                return [a] if self.move_robot() else None

            robot = {}
            for ang in ("gamma", "delta"):
                real = getattr(self.diffractometer, f"{ang}_robot")
                v = AdjustableVirtual([real], lambda a: a, rob_set, name=f"{ang}_robot", check_limits=True)
                v.get_limits = real.get_limits
                robot[ang] = v
            adjustables_dict.update(robot)

        ### phi constraint as thc.phi_wobble, unless diffcalc made one already
        if _config_flag(cfg, "thc") and hasattr(self.diffractometer, "thc"):
            if not hasattr(self.diffractometer.thc, "phi_wobble"):
                self.diffractometer.thc._append(
                    AdjustableVirtual, [self.constraints.phi], lambda a: a, lambda a: [a], name="phi_wobble"
                )

        self._diff_adjs = {}
        self._diff_adjs_constrained = {}
        for adj in adjs:
            real = adjustables_dict.get(adj)
            is_failed = isinstance(real, FailedComponent)
            if real is not None and not is_failed and real.__class__ is not DetectorVirtual:
                self._diff_adjs[adj] = real
                continue
            # absent (virtual in this geometry), failed, or a virtual
            # placeholder another calculator made: the constraint value is
            # used as the angle
            self._diff_adjs_constrained[adj] = self.constraints.__dict__[adj]
            if is_failed:
                logger.warning("diffractometer angle '%s' failed to initialize; recspace uses constraints.%s instead "
                               "(h, k, l read NaN while that is unset).", adj, adj)
            elif real is None:
                # only a mirror of the constraint for display/status; the
                # calculations use the constraint, so the crystal works
                # without it
                try:
                    self.diffractometer._append(
                        DetectorVirtual,
                        [self.constraints.__dict__[adj]],
                        lambda a: a,
                        name=adj,
                        is_setting=False,
                        is_display=True,
                        optional=False,
                    )
                except Exception as e:
                    logger.warning("could not show constraints.%s as %s.%s: %s: %s", adj,
                                   getattr(self.diffractometer, "name", "diffractometer"), adj, type(e).__name__, e)

        def make_get(i):
            return lambda *args, **kwargs: self._current_hkl()[i]

        def make_set(i):
            def set_(val):
                hkl = [None, None, None]
                hkl[i] = val
                return self._calc_angles_unique_diffractometer(hkl)

            return set_

        targets = list(self._diff_adjs.values())
        for i, n in enumerate("hkl"):
            self._append(AdjustableVirtual, targets, make_get(i), make_set(i), name=n, change_simultaneously=True)
        self._append(
            AdjustableVirtual,
            targets,
            # a list, not an ndarray: memories/status are written as JSON
            lambda *args, **kwargs: [float(v) for v in self._current_hkl()],
            self._calc_angles_unique_diffractometer,
            name="hkl",
        )

    def _current_hkl(self):
        """calc_hkl() for the readbacks; NaN where an angle cannot be read,
        so that one failed motor does not break the display."""
        try:
            return self.calc_hkl()
        except ValueError:
            return np.full(3, np.nan)

    # --- angle bookkeeping ------------------------------------------------------

    def convert_from_you(self, **kwargs):
        if self._kappa:
            eta_kap, kappa, phi_kap = self.diffractometer.calc_you2kappa(kwargs["eta"], kwargs["chi"], kwargs["phi"])
            kwargs.update({"eta_kap": eta_kap, "kappa": kappa, "phi_kap": phi_kap})
        return {key: kwargs[key] for key in self._diff_adjs.keys()}

    def convert_to_you(self, gamma=None, mu=None, delta=None, eta=None, chi=None, phi=None,
                       eta_kap=None, kappa=None, phi_kap=None):
        if self._kappa:
            eta, chi, phi = self.diffractometer.calc_kappa2you(eta_kap, kappa, phi_kap)
        return gamma, mu, delta, eta, chi, phi

    def get_diffractometer_angles(self):
        """(mu, delta, gamma, eta, chi, phi) now, diffcalc's Position order."""
        gamma, mu, delta, eta, chi, phi = self.convert_to_you(
            **{key: adj() for key, adj in {**self._diff_adjs, **self._diff_adjs_constrained}.items()}
        )
        return mu, delta, gamma, eta, chi, phi

    def _angles(self, mu=None, delta=None, gamma=None, eta=None, chi=None, phi=None):
        """{circle: degrees}, current values for the ones not given."""
        given = [mu, delta, gamma, eta, chi, phi]
        if all(v is not None for v in given):
            return rc.position_to_angles(given)
        cur = self.get_diffractometer_angles()
        angles = [c if v is None else v for v, c in zip(given, cur)]
        missing = [n for n, v in zip(rc.POSITION_ORDER, angles) if v is None]
        if missing:
            raise ValueError(f"no value for {', '.join(missing)}: not readable (failed to initialize?) and "
                             f"no constraint value; give it, e.g. calc_hkl({missing[0]}=0), or set "
                             f"constraints.{missing[0]}(...)")
        return rc.position_to_angles(angles)

    def _calc_angles_unique_diffractometer(self, hkl):
        free = _energy_limits(self._constraint_dict().get("energy"))
        if free is not None:
            raise ValueError(f"The energy is a free constraint (constraints.energy = {free}): a move would "
                             "need the photon energy changed too, which hkl moves never do. See the "
                             "solutions' energies with calc_angles(); set the energy, then hold it again "
                             "with constraints.energy(None).")
        _, targets = self._unique_solution(*hkl)
        return [targets[tk] for tk in self._diff_adjs.keys()]

    def fit_target_into_limits(self, **kwargs):
        """The motor targets of a You-angle solution, each shifted by +-360
        if that brings it inside its limits; None if any stays outside."""
        out = {}
        for axname, value in self.convert_from_you(**kwargs).items():
            adj = self._diff_adjs[axname]
            if not hasattr(adj, "get_limits"):
                raise Exception(f"Failed to get limits of adjustable {adj.name}")
            v = rc.wrap_into_limits(value, adj.get_limits())
            if v is None:
                return None
            out[axname] = v
        return out

    def check_target_value_within_limits(self, **kwargs):
        return self.fit_target_into_limits(**kwargs) is not None

    def _limits_str(self):
        return "".join(f"{n}: {a.get_limits()}\n" for n, a in self._diff_adjs.items() if hasattr(a, "get_limits"))

    # --- crystal and UB ---------------------------------------------------------

    def _ub(self):
        ub = self.ub_matrix()
        if not len(ub):
            n_o, n_r = len(self.orientations()), len(self.reflections())
            raise ValueError(f"No UB matrix for {self.name} yet ({n_o} orientation(s), {n_r} reflection(s) "
                             f"stored): " + (f"run {self.name}.calc_ub()" if n_o + n_r >= 2 else
                                             "add two orientations or reflections, then calc_ub()"))
        return np.asarray(ub, float)

    def _set_u(self, U, unit_cell=None):
        U = np.asarray(U, float)
        uc = unit_cell or self.unit_cell()
        self.u_matrix.set_target_value(U.tolist()).wait()
        self.ub_matrix.set_target_value((U @ rc.lattice_b(uc)).tolist()).wait()

    def new_ub(self, cif=None):
        """Set lattice, surface normal and two mounting directions
        interactively and calculate UB.

        The surface normal (which lattice planes form the surface) is asked
        on its own; the mounting directions are given as they lie with the
        sample circles at the mount angles (asked first; default the values
        the constraints hold them at, e.g. chi = 90 on gps, else 0), in the
        lab frame (``frame()``), e.g. (001) along "x+" and (110) along "beam".
        The lattice can come from a CIF file instead (``cif``, or a path
        given at the first question; ``load_cif``).
        """
        crystal_name = input(f"Name of the crystal: ({self.name})") or str(self.name)
        if cif is None:
            while True:
                text = input("CIF file for lattice, space group and atoms (Enter: type the lattice): ").strip()
                if not text:
                    break
                try:
                    self.load_cif(text.strip("'\""))
                    cif = text
                    break
                except Exception as e:
                    print(f"  could not read it: {type(e).__name__}: {e}")
        if cif is not None:
            uc = self.unit_cell()
            a, b, c, alpha, beta, gamma = (float(uc[k]) for k in ("a", "b", "c", "alpha", "beta", "gamma"))
        else:
            a = float(input("Lattice constant a (1): ") or 1)
            b = float(input(f"Lattice constant b ({a}): ") or a)
            c = float(input(f"Lattice constant c ({a}): ") or a)
            alpha = float(input("Angle alpha (90): ") or 90)
            beta = float(input(f"Angle beta ({alpha}): ") or alpha)
            gamma = float(input(f"Angle gamma ({alpha}): ") or alpha)

        def ask_hkl(prompt, default, allow_none=False):
            while True:
                text = input(prompt).strip()
                if not text:
                    return default
                if allow_none and text.lower() in ("none", "-", "no"):
                    return None
                v = rc.parse_triple(text)
                if v is not None and any(v):
                    return v
                print("  Miller indices h k l of the crystal, e.g. 0 0 1, (0,0,1) or (001)"
                      + (" -- where it points in the lab is asked next" if text[0].isalpha() and not allow_none
                         else "")
                      + (", or none" if allow_none else ""))

        def ask_dir(prompt, default):
            while True:
                text = input(prompt).strip() or default
                try:
                    return circle_at_mount(text) or rc.lab_direction(text)
                except ValueError as e:
                    print(f"  {e}")

        def circle_at_mount(text):
            # 'phi', '-chi', ...: that circle's axis with the sample circles at the mount angles
            name = text.strip().lower().strip("+- ")
            names = [c.name for c in rc.GEOMETRY.sample]
            if name not in names:
                return None
            R = np.eye(3)
            for c in rc.GEOMETRY.sample[:names.index(name)]:
                R = R @ c.matrix(mount.get(c.name, 0.0))
            return (R @ np.asarray(rc.lab_direction(text), float) + 0.0).tolist()

        def fmt(v):
            return " ".join(f"{x:g}" for x in v)

        print()
        print(rc.frame_description())
        print(
            "\nDirections in the crystal are Miller indices h k l, the normal of the lattice\n"
            "planes (hkl) (a reciprocal-lattice direction), e.g. 0 0 1, (0,0,1) or (001).\n"
            "Directions in the lab: an axis (x+, y-, ...), beam, up, down, phi or -phi (along\n"
            "the phi axis), or 3 numbers. Defaults in [brackets].\n"
            "\nSurface normal: which lattice planes form the sample surface. Used for the\n"
            "incidence/exit angles betain, betaout (bin_eq_bout); none for a sample\n"
            "without a defined surface. It does not orient the crystal."
        )
        normal = ask_hkl("Surface normal in the crystal, h k l, or none [0 0 1]: ", [0, 0, 1], allow_none=True)
        print(
            "\nOrientation: how the crystal is mounted, from two crystal directions and where\n"
            "each points in the lab (x+ left, y+ up, z+ = beam, the direction the X-rays\n"
            "travel), with the sample circles at the mount angles asked first. The first\n"
            "direction is matched exactly; the second only fixes the rotation about the first\n"
            "(its part perpendicular to the first is used). The surface normal is a natural\n"
            "first direction, but any is fine."
        )
        mount = self._ask_mount_angles()
        position = None if not any(mount.values()) else rc.angles_to_position(
            {**{c: 0.0 for c in rc.POSITION_ORDER}, **mount})
        R = rc.GEOMETRY.sample_matrix(mount)
        phi_axis = rc._axis_name(np.round(R @ np.asarray(rc.GEOMETRY.sample[-1].axis, float), 12) + 0.0)
        first_default = normal if normal is not None else [0, 0, 1]
        first_dir_default = "y+" if phi_axis in ("y+", "y-") else "x+"
        first = ask_hkl(f"1st direction in the crystal, h k l [{fmt(first_default)}]: ", first_default)
        first_dir = ask_dir(f"  ... points in the lab along [{first_dir_default}] (the phi axis is {phi_axis}): ",
                            first_dir_default)
        second_default = [0, 1, 0] if np.allclose(np.cross(first, [1, 0, 0]), 0) else [1, 0, 0]
        second = ask_hkl(f"2nd direction in the crystal, h k l [{fmt(second_default)}]: ", second_default)
        second_dir = ask_dir("  ... points in the lab along [beam = z+, the X-ray direction]: ", "beam")
        self.set_unit_cell(crystal_name, a, b, c, alpha, beta, gamma)
        self.orientations.set_target_value([]).wait()
        self.add_orientation(first, first_dir, position=position, tag="mount 1")
        self.add_orientation(second, second_dir, position=position, tag="mount 2")
        if normal is None:
            self.del_surface_normal()
        else:
            self.set_surface_normal(normal)
        self.calc_ub()
        print(self.summary())
        print("UB was calculated - next please set the constraints (.constraints) and the limits of the diffractometer motors")

    def _mount_angles_default(self) -> dict:
        """The sample circles at which a mount is described: the values the
        crystal's constraints hold them at (e.g. chi = 90 on a surface
        diffractometer), the others 0."""
        try:
            cons = dict(self.constraints._base_dict())
        except Exception:
            cons = {}
        out = {}
        for c in rc.SAMPLE_CIRCLES:
            try:
                out[c] = float(cons.get(c)) + 0.0
            except (TypeError, ValueError):
                out[c] = 0.0
        return out

    def _ask_mount_angles(self) -> dict:
        default = self._mount_angles_default()
        names = " ".join(rc.SAMPLE_CIRCLES)
        text = " ".join(f"{default[c]:g}" for c in rc.SAMPLE_CIRCLES)
        while True:
            answer = input(f"Mount angles {names} at which the directions below hold [{text}]: ").strip()
            if not answer:
                return default
            parts = [x for x in answer.replace(",", " ").strip("()[] ").split() if x]
            try:
                values = [float(x) for x in parts]
            except ValueError:
                values = []
            if len(values) == len(rc.SAMPLE_CIRCLES):
                return dict(zip(rc.SAMPLE_CIRCLES, values))
            print(f"  {len(rc.SAMPLE_CIRCLES)} numbers, {names}, e.g. {text}")

    def set_unit_cell(self, name_crystal, a=None, b=None, c=None, alpha=None, beta=None, gamma=None,
                      space_group=None):
        """Set the lattice. An existing U is kept and UB recalculated with the
        new lattice (diffcalc kept the old UB until the next calc_ub).
        ``space_group`` (name or number) as in ``set_space_group``; without
        it the stored one is kept, and so is a CIF's structure (``load_cif``)."""
        uc = {"name": name_crystal, "a": a, "b": b, "c": c, "alpha": alpha, "beta": beta, "gamma": gamma}
        if space_group is not None:
            uc["space_group"] = _space_group_name(space_group)
        elif self.unit_cell().get("space_group"):
            uc["space_group"] = self.unit_cell()["space_group"]
        if self.unit_cell().get("structure"):
            uc["structure"] = self.unit_cell()["structure"]
        self.unit_cell.set_target_value(uc).wait()
        if len(self.u_matrix()):
            self._set_u(self.u_matrix(), uc)

    def load_cif(self, path, block=0):
        """Lattice, space group and atom sites from a CIF file (path or its
        text). An existing U is kept (UB follows the new lattice); the sites
        are kept with the unit cell for the reflections app's structure
        factors. Returns the hklforge ``Structure``."""
        from hklforge.crystal.structure import read_cif

        st = read_cif(path, block=block)
        uc = {"name": st.name or self.name, **{k: float(st.cell[k]) for k in ("a", "b", "c", "alpha", "beta", "gamma")},
              "structure": st.to_dict()}
        if st.space_group is not None:
            uc["space_group"] = st.space_group.name
        self.unit_cell.set_target_value(uc).wait()
        if len(self.u_matrix()):
            self._set_u(self.u_matrix(), uc)
        print(f"{self.name}: {st.name or 'CIF'}: a={uc['a']:g}, b={uc['b']:g}, c={uc['c']:g}, "
              f"alpha={uc['alpha']:g}, beta={uc['beta']:g}, gamma={uc['gamma']:g}, "
              f"space group {uc.get('space_group', 'unknown')}, {len(st.sites)} site(s)")
        for note in st.notes:
            print("  note:", note)
        return st

    def set_space_group(self, space_group=None):
        """Space group of the crystal (name like "Fd-3m", "R-3m", "P6_3/mmc"
        or number), stored with the unit cell; None removes it.

        Not needed for angles. With it the 3D view (``widget``, ``geom``)
        shows the Brillouin-zone special points and paths (Gamma, X, L, ...)
        and draws the zones the detector sees with the right lattice
        centring; it also warns about a cell that does not fit the group."""
        uc = dict(self.unit_cell())
        if space_group is None:
            uc.pop("space_group", None)
            self.unit_cell.set_target_value(uc).wait()
            print(f"{self.name}: no space group")
            return None
        name = _space_group_name(space_group)
        uc["space_group"] = name
        self.unit_cell.set_target_value(uc).wait()
        from hklforge.crystal.cell import check_cell
        from hklforge.crystal.spacegroups import SpaceGroup
        sg = SpaceGroup(name)
        print(f"{self.name}: space group {sg.name} ({sg.system}, {sg.centring} lattice)")
        cell = {k: float(uc[k]) for k in ("a", "b", "c", "alpha", "beta", "gamma")}
        for note in check_cell(cell, sg):
            print("  note:", note)
        return sg.name

    @property
    def _space_group(self):
        """The stored space group name, or None."""
        return self.unit_cell().get("space_group") or None

    def set_reference(self, hkl=None, phi=None):
        """Reference vector behind alpha, beta, psi, naz and tau: Miller
        indices (``hkl``, follows the crystal) or a phi-frame direction
        (``phi``). diffcalc's default is hkl (1, 0, 0)."""
        self._set_vector("reference", hkl, phi)

    def set_surface_normal(self, hkl=None, lab=None):
        """Define the sample surface: which lattice planes form it.

        A property of the crystal of its own, independent of the
        orientations (which say how the crystal is mounted). It is behind
        the incidence and exit angles betain, betaout and bin_eq_bout, the
        3D view's surface plane and ``pseudo_angles``.

        - ``hkl``: Miller indices, [0, 0, 1] or "(001)"; non-integer for a
          miscut. Follows the crystal: a new UB turns it along.
        - ``lab``: where the normal points with all angles at 0 (as in
          ``add_orientation``: "x+", "beam", 3 numbers, ...), e.g. measured
          with a laser. Fixed to the sample stage: a new UB does not turn it.

        ``del_surface_normal()`` removes it.
        """
        if isinstance(hkl, str):
            hkl = rc.parse_triple(hkl)
            if hkl is None:
                raise ValueError("hkl as Miller indices, e.g. [0, 0, 1] or '(001)'")
        self._set_vector("surface", hkl, None if lab is None else rc.lab_direction(lab))
        print("surface normal: " + self._surface_text())

    def del_surface_normal(self):
        """Remove the surface normal (a sample without a defined surface)."""
        v = self.vectors()
        v.pop("surface", None)
        self.vectors.set_target_value(v).wait()

    def set_surface(self, hkl=None, phi=None):
        """diffcalc's name of ``set_surface_normal``; ``phi`` is the
        phi-frame direction, i.e. the lab direction at all angles 0."""
        self.set_surface_normal(hkl=hkl, lab=phi)

    def _surface_text(self):
        spec = self._surface
        if not spec:
            return "not defined (set_surface_normal(hkl); needed for betain, betaout, bin_eq_bout)"
        try:
            ub = self._ub()
        except ValueError:
            ub = None
        if spec.get("hkl") is not None:
            text = f"({' '.join(f'{x:g}' for x in spec['hkl'])}) in the crystal"
            if ub is not None:
                text += f", along {rc._axis_name(np.round(rc.vector_phi(spec, ub), 4))} at all angles 0"
            return text
        text = f"fixed to the stage, along {rc._axis_name(np.round(rc.vector_phi(spec, None), 4))} at all angles 0"
        if ub is not None:
            text += f" = hkl ({' '.join(f'{x + 0.0:.3g}' for x in np.round(rc.vector_hkl(spec, ub), 4))})"
        return text

    def _set_vector(self, which, hkl, phi):
        if (hkl is None) == (phi is None):
            raise ValueError("give hkl or phi")
        v = self.vectors()
        v[which] = {"hkl": list(map(float, hkl))} if hkl is not None else {"phi": list(map(float, phi))}
        self.vectors.set_target_value(v).wait()

    @property
    def _reference(self):
        return self.vectors().get("reference", rc.DEFAULT_REFERENCE)

    @property
    def _surface(self):
        return self.vectors().get("surface")

    def add_reflection(self, h, k, l, mu=None, delta=None, gamma=None, eta=None, chi=None, phi=None,
                       energy=None, tag=None):
        """Add a reference reflection, add_reflection(2, 2, 0).

        Angles not given are the current diffractometer angles, the energy
        defaults to the mono/machine energy (eV).
        """
        if any(hasattr(i, "__len__") for i in (h, k, l)):
            print("Please enter hkl as touple: add_reflection(h, k, l)")
            return
        angs = rc.angles_to_position(self._angles(mu, delta, gamma, eta, chi, phi))
        if energy is None:
            energy = self.get_energy()
        self.reflections.set_target_value(
            self.reflections() + [{"hkl": [h, k, l], "position": angs, "energy": energy, "tag": tag}]
        ).wait()

    def del_reflection(self, idx):
        refls = self.reflections()
        removed = refls.pop(idx)
        self.reflections.set_target_value(refls).wait()
        print(f"Removed reflection {removed}")

    def add_orientation(self, hkl, xyz, position=None, tag=None):
        """Add a reference orientation: the crystal direction ``hkl`` points
        along the lab direction ``xyz`` with all angles at 0 (or at
        ``position``, a list in Position order).

        - ``hkl``, in the crystal: Miller indices, the normal of the lattice
          planes (hkl), i.e. a reciprocal-lattice direction (not a real-space
          [uvw]); [0, 0, 1] or a string like "(001)".
        - ``xyz``, in the lab (``frame()`` prints it): an axis ('x+', 'y-',
          ...), 'beam', 'up', 'down', a circle ('phi', '-phi': along its
          rotation axis) or 3 numbers.

        E.g. ``add_orientation([0, 0, 1], "x+")``. This only orients the
        crystal; the surface normal is set on its own (``set_surface_normal``).
        """
        if isinstance(hkl, str) and rc.parse_triple(hkl) is not None:
            hkl = rc.parse_triple(hkl)
        if not hasattr(hkl, "__len__") or isinstance(hkl, str):
            print("Please enter hkl as Miller indices: add_orientation([h, k, l], ...) or add_orientation('(001)', ...)")
            return
        xyz = rc.lab_direction(xyz)
        self.orientations.set_target_value(
            self.orientations() + [{"hkl": list(hkl), "xyz": xyz, "position": position, "tag": tag}]
        ).wait()

    def frame(self):
        """Print the diffractometer frame that directions refer to."""
        print(rc.frame_description())

    def del_orientation(self, idx):
        oris = self.orientations()
        removed = oris.pop(idx)
        self.orientations.set_target_value(oris).wait()
        print(f"Removed orientation {removed}")

    def calc_ub(self, idx1=0, idx2=1):
        """Calculate U (and UB) from two references. The first is matched
        exactly, the second only fixes the rotation about the first (its
        part perpendicular to the first is used), as in Busing & Levy.

        As diffcalc: an index refers to a reflection, or to the orientation
        with that index if there are not that many reflections; a string is a
        tag. ``idx2=None`` uses reflection ``idx1`` alone: the current U turned
        by the smallest rotation that puts that reflection where it was
        measured (the rotation about its Q is kept).
        """
        U, used = rc.calc_u(self.unit_cell(), self.reflections(), self.orientations(), idx1, idx2,
                            U0=self.u_matrix())
        self._set_u(U)
        print(f"UB calculated from {used}.")

    def refine_ub(self, hkl, mu=None, delta=None, gamma=None, eta=None, chi=None, phi=None, energy=None,
                  refine_lattice=False, refine_umatrix=False):
        """Refine with one reflection: the lattice constants along non-zero
        indices are scaled to the measured d (``refine_lattice``), U is turned
        to put hkl onto the measured Q (``refine_umatrix``, accurate up to a
        rotation about Q). Angles default to the current ones. Nothing is
        applied unless asked for; what would change is printed either way."""
        angles = self._angles(mu, delta, gamma, eta, chi, phi)
        if energy is None:
            energy = self.get_energy()
        uc = self.unit_cell()
        U = np.asarray(self.u_matrix(), float)
        new_cell, M, scale, miscut = rc.refine_from_reflection(uc, U, self._ub(), hkl, angles, energy)
        print(f"d measured / d calculated = {scale:.6f}; misorientation {miscut:.4f} deg")
        if new_cell is not None and refine_lattice:
            self.set_unit_cell(**{"name_crystal": uc["name"], **{k: new_cell[k] for k in ("a", "b", "c", "alpha", "beta", "gamma")}})
            print("Lattice refined:", {k: round(new_cell[k], 6) for k in ("a", "b", "c")})
        if M is not None and refine_umatrix:
            self._set_u(M @ U)
            print("U matrix refined.")
        if not (refine_lattice or refine_umatrix):
            print("Nothing applied; use refine_lattice=True and/or refine_umatrix=True.")

    def fit_ub(self, indices=None, refine_lattice=False, refine_umatrix=True):
        """Least-squares UB from 3 or more reflections (all by default)."""
        U, lat, rms = rc.fit_ub(self.reflections(), indices)
        uc = {**self.unit_cell(), **lat} if refine_lattice else self.unit_cell()
        print(U)
        for k in ("a", "b", "c", "alpha", "beta", "gamma"):
            print(f"{k:8}: {lat[k]}")
        print(f"rms residual of Q: {rms:.3g} 1/A")
        if refine_lattice:
            self.unit_cell.set_target_value(uc).wait()
            print("\nFitted lattice applied")
        else:
            print("\nFitted lattice not applied. To apply it, set refine_lattice=True")
        if refine_umatrix:
            self._set_u(U, uc)
            print("Fitted U matrix applied")
        else:
            print("Fitted U matrix not applied. To apply it, set refine_umatrix=True")
            if refine_lattice:
                self._set_u(self.u_matrix(), uc)

    def summary(self):
        """Lattice, U/UB, reference vectors and the stored reference data."""
        uc = self.unit_cell()
        lines = [f"crystal {self.name} ({uc.get('name', '')})",
                 "  lattice: " + ", ".join(f"{k}={uc[k]:g}" for k in ("a", "b", "c", "alpha", "beta", "gamma")),
                 "  space group: " + (uc.get("space_group") or "not set (set_space_group)"),
                 "  surface normal: " + self._surface_text()]
        if len(self.ub_matrix()):
            ub = self._ub()
            lines.append("  UB:\n" + "\n".join("    " + " ".join(f"{x: 10.5f}" for x in r) for r in ub))
            spec = self._reference
            lines.append(f"  reference: {spec}  -> phi {np.round(rc.vector_phi(spec, ub), 5).tolist()}")
        else:
            lines.append("  UB: not calculated")
        for i, o in enumerate(self.orientations()):
            lines.append(f"  orientation {i}: hkl {o['hkl']} along {rc._axis_name(o['xyz'])}  {o.get('tag') or ''}")
        for i, r in enumerate(self.reflections()):
            pos = ", ".join(f"{n}={v:.3f}" for n, v in zip(rc.POSITION_ORDER, r["position"]))
            lines.append(f"  reflection {i}: hkl {r['hkl']} at {pos}, {r['energy']:.1f} eV  {r.get('tag') or ''}")
        return "\n".join(lines)

    # --- angles <-> hkl ---------------------------------------------------------

    def _constraint_dict(self, constraints_update=None, h2=None, detector=None):
        cons = dict(self.constraints._base_dict())
        cons.update(constraints_update or {})
        if h2 is not None:
            cons["h2"] = list(h2)
        if detector is not None:
            cons["h2_detector"] = detector
        return cons

    def calc_angles(self, h=None, k=None, l=None, energy=None, constraints_update={}, h2=None, detector=None):
        """All diffractometer solutions for (h, k, l) at ``energy`` (eV),
        ignoring motor limits, as a DataFrame (one row per solution). With
        the energy free (``constraints.energy([lo, hi])``) ``energy`` is not
        used and each solution has its own (column "energy").

        h, k, l not given are the current values, energy the mono/machine
        energy. ``constraints_update`` overrides stored constraints for this
        call only; ``h2``/``detector`` likewise set the two-reflection mode.
        """
        if None in (h, k, l):
            cur = self.calc_hkl()
            h, k, l = [c if v is None else v for v, c in zip((h, k, l), cur)]
        if energy is None:
            energy = self.get_energy()
        cons = self._constraint_dict(constraints_update, h2, detector)
        if self._surface is None:
            used = [n for n in ("betain", "betaout", "bin_eq_bout") if cons.get(n) not in (None, "", False)]
            if used:
                raise ValueError(f"The constraint {used[0]} needs the surface normal of {self.name}: "
                                 f"{self.name}.set_surface_normal([h, k, l])")
        sols = rc.solve(self._ub(), energy, (h, k, l), cons, self._reference, self._surface)
        cols = (list(rc.POSITION_ORDER) + (["energy"] if any("energy" in s for s in sols) else [])
                + [v for v in rc.VIRTUAL_ORDER if any(v in s for s in sols)])
        return pd.DataFrame([[s.get(c, np.nan) for c in cols] for s in sols], columns=cols,
                            index=[f"sol. {n}" for n in range(len(sols))])

    def calc_angles_two(self, hkl1, hkl2, detector="h1", energy=None, constraints_update={}):
        """Solutions with both reflections in Bragg condition.

        Needs two sample circles left free by the constraints (plus the
        detector circles), e.g. constraints_update=dict(mu=0, eta=0) or the
        stored ones. ``detector``: "h1" puts the detector on ``hkl1``,
        "between" on the bisector of both outgoing beams. Columns
        ``separation`` (angle between the two spots) and ``tdet_max`` (mm,
        largest distance for a 77 mm detector) are added.
        """
        if energy is None:
            energy = self.get_energy()
        df = self.calc_angles(*hkl1, energy=energy, constraints_update=constraints_update, h2=hkl2, detector=detector)
        sp = [self.spots([hkl1, hkl2], energy=row.get("energy", energy), **{n: row[n] for n in rc.POSITION_ORDER})
              for _, row in df.iterrows()]
        df["separation"] = [s["separation"] for s in sp]
        df["tdet_max"] = [s["tdet_max"] for s in sp]
        return df

    def _ranges(self):
        if self._solution_ranges is None:
            return {}
        try:
            return dict(self._solution_ranges())
        except Exception:
            return {}

    def calc_angles_unique(self, h=None, k=None, l=None, energy=None):
        """The one solution for (h, k, l) inside the motor limits and the
        solution ranges of ``set_constraints``, as a dict. Raises if there
        are none or several (adjust the soft limits or the ranges)."""
        return self._unique_solution(h, k, l, energy)[0]

    def _unique_solution(self, h=None, k=None, l=None, energy=None):
        """(solution dict, motor targets inside the limits)."""
        df = self.calc_angles(h, k, l, energy)
        ranges = self._ranges()
        fitted = [self.fit_target_into_limits(**df.loc[idx].to_dict())
                  if rc.in_ranges(df.loc[idx].to_dict(), ranges) else None for idx in df.index]
        idx_in = [idx for idx, f in zip(df.index, fitted) if f is not None]
        if len(idx_in) != 1:
            if idx_in:
                print(f"There is not a unique angular configuration to reach ({h},{k},{l}), please change "
                      "the diffractometer motor soft limits to allow only one of the solutions shown below.")
            else:
                print("There is no angular configuration, which is allowed for the current diffractometer "
                      "motor soft limits. please check the diffractometer limits to allow one of the solutions shown below.")
            print("Current limits are:\n" + self._limits_str())
            if ranges:
                print("Solution ranges (set_constraints) are:\n"
                      + "".join(f"{n}: ({lo:g}, {hi:g})\n" for n, (lo, hi) in ranges.items()))
            print("Solutions:")
            print(df.loc[idx_in] if idx_in else df)
            raise Exception("No unique solution")
        sol = df.loc[idx_in[0]].to_dict()
        fit = next(f for f in fitted if f is not None)
        if not self._kappa:
            sol.update(fit)
        return sol, fit

    def calc_hkl(self, mu=None, delta=None, gamma=None, eta=None, chi=None, phi=None, energy=None):
        """(h, k, l) at the given (default: current) angles and energy (eV)."""
        angles = self._angles(mu, delta, gamma, eta, chi, phi)
        if energy is None:
            energy = self.get_energy()
        return rc.calc_hkl(self._ub(), energy, angles)

    def pseudo_angles(self, mu=None, delta=None, gamma=None, eta=None, chi=None, phi=None):
        """All virtual angles (theta, qaz, alpha, beta, psi, naz, tau, betain,
        betaout, omega) at the given (default: current) angles."""
        return rc.pseudo_angles(self._ub(), self._angles(mu, delta, gamma, eta, chi, phi),
                                self._reference, self._surface)

    def spots(self, hkls, mu=None, delta=None, gamma=None, eta=None, chi=None, phi=None, energy=None,
              width=77.0, height=77.0):
        """Outgoing beams of ``hkls`` at the given (default: current) angles:
        their angles from the detector centre (``off_axis``), the largest
        separation, and ``tdet_max``, the largest distance (units of
        width/height, mm) keeping all spots on the detector face."""
        if energy is None:
            energy = self.get_energy()
        return rc.spots(self._ub(), energy, self._angles(mu, delta, gamma, eta, chi, phi), hkls, width, height)

    def calc_angles_plot(self, h=None, k=None, l=None, det_distance=500, energy=None, constraints_update={},
                         solution_index=0, clear_fig=True, ax=None):
        from matplotlib import pyplot as plt
        from scipy.spatial.transform import Rotation

        if energy is None:
            energy = self.get_energy()
        solution = self.calc_angles(h=h, k=k, l=l, energy=energy, constraints_update=constraints_update).iloc[solution_index]
        b2y = (Rotation.from_rotvec(-np.pi / 2 * np.array([0, 0, 1])).as_matrix()
               @ Rotation.from_rotvec(-np.pi / 2 * np.array([0, 1, 0])).as_matrix())
        fig = plt.figure(f"Recspace {self.name} (h,k,l) = ({h},{k},{l})")
        if clear_fig:
            fig.clf()
        self.diffractometer.recspace_conv.plot_geom(
            mu=solution["mu"], eta=solution["eta"], chi=solution["chi"], phi=solution["phi"],
            gamma=solution["gamma"], delta=solution["delta"], energy=energy,
            detector_distance=det_distance, fig=fig, ax=ax,
            ub_matrix=np.linalg.inv(b2y) @ self._ub(),
        )
        return solution

    # --- visualisation ------------------------------------------------------------

    def widget_geom(self, h=None, k=None, l=None, energy=None, h2=None, detector=None, open_browser=True):
        """Browser page with the 3D reciprocal-space view: the current
        position, every stored reflection and, with an hkl given, every
        solution for it, clickable in a sidebar with their angles."""
        from eco.widgets.recspace_widget import geom_page

        return geom_page(self, hkl=None if h is None else (h, k, l), energy=energy, h2=h2,
                         detector=detector, open_browser=open_browser)

    def widget_reflections(self, h=None, k=None, l=None, h2=None, energy=None, app=None, distance=None):
        """Interactive reflections app, inline ipywidgets in Jupyter; from a
        terminal it opens ``widget_geom`` in the browser instead.

        ``app="full"`` (default when the installed escape has it) is the
        bernina-scripts / Binder app (``escape.bernina.apps.reflections``)
        linked to this crystal: sample with CIF, orientations and mount
        angles, constraints (the diffractometer's, else its setup: THC, GIC
        or You-B), solutions, the 3D view, reflection tables, reachable
        reflections, the detector map, grazing incidence; "current" buttons
        for the energy, angles, detector and tdet (``distance`` overrides
        it); "write to crystal ..." writes edits back after a confirm. See
        ``eco.widgets.recspace_app``. ``app="simple"``: eco's own solution
        browser (``eco.widgets.recspace_widget``). The hkl defaults to 0 0 0,
        the energy to the beamline's."""
        from eco.utilities.utilities import is_notebook

        if not is_notebook():
            return self.widget_geom(h, k, l, energy=energy, h2=h2)
        hkl = None if h is None else (h, k, l)
        from eco.widgets import recspace_app

        if app is None:
            app = "full" if recspace_app.app_available() else "simple"
        if app == "full":
            return recspace_app.open_app(self, hkl=hkl, energy=energy, h2=h2, distance=distance).ui
        from eco.widgets.recspace_widget import ReflectionsApp

        return ReflectionsApp(self, hkl=hkl, h2=h2).widget

    def show_you_geometry(self):
        from PIL import Image

        Image.open(YOU_GEOMETRY_PNG).show()

    # --- energy -------------------------------------------------------------------

    def get_energy(self):
        if self._energy_source is not None:
            return float(self._energy_source())
        from epics import PV

        energy = PV(ENERGY_PV).value
        if energy is None:
            raise ValueError("Getting energy from monochromator / machine returned None")
        return energy

    def en2lam(self, en):
        """input: energy in eV, returns wavelength in A"""
        return rc.en2lam(en)

    def lam2en(self, lam):
        """input: wavelength in A, returns energy in eV"""
        return rc.lam2en(lam)
