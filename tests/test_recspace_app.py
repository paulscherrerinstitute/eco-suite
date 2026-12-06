"""The full reflections app (escape's) linked to a recspace crystal: what it
starts from, the current state, and writing back."""
import contextlib
import io

import numpy as np
import pytest

pytest.importorskip("hklforge")
pytest.importorskip("ipywidgets")
pytest.importorskip("escape.bernina.apps.reflections")
import matplotlib  # noqa: E402

matplotlib.use("Agg")

from escape.bernina import diffraction as dif  # noqa: E402

from eco.utilities import recspace_calc as rc  # noqa: E402
from eco.utilities.recspace_hklforge import _space_group_name as sgn  # noqa: E402
from eco.widgets import recspace_app as ra  # noqa: E402

from test_recspace_hklforge import ENERGY, _set, _si, rs  # noqa: E402,F401

STO_CIF = """data_SrTiO3
_cell_length_a 3.905
_cell_length_b 3.905
_cell_length_c 3.905
_cell_angle_alpha 90
_cell_angle_beta 90
_cell_angle_gamma 90
_symmetry_space_group_name_H-M 'P m -3 m'
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
_atom_site_fract_y
_atom_site_fract_z
Sr1 Sr 0 0 0
Ti1 Ti 0.5 0.5 0.5
O1 O 0.5 0.5 0
"""


def _quiet(f, *a, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return f(*a, **kw)


def _app_ub(sample_cfg):
    return dif.Sample.from_text({k[3:]: sample_cfg[k] for k in sample_cfg if k.startswith("uc_")},
                                sample_cfg["orientations"], sample_cfg["surface_normal"],
                                sample_cfg["reference"], sample_cfg["mount"]).UB


def test_config_reproduces_the_crystal(rs):
    c = _si(rs)
    host = ra.CrystalHost(c, hkl=(1, 1, 1))
    cfg = host.config()
    assert np.allclose(_app_ub(cfg["sample"]), c._ub(), atol=1e-9)
    assert cfg["sample"]["mount"] == "0 0 0 0"
    assert cfg["hkl"]["h"] == 1 and cfg["energy"] == ENERGY
    assert cfg["preset"] == "sd"                      # nothing held, no THC/GIC: You-B
    assert ra.CrystalHost(c).config()["hkl"]["h"] == 0.0     # no hkl given: 0 0 0


def test_held_constraints_and_mount_at_chi_90(rs):
    c = _si(rs)
    _set(rs, mu=0, eta=0, chi=90)
    rs.solution_ranges.set_target_value({"delta": [10.0, 120.0]}).wait()
    cfg = ra.CrystalHost(c).config()
    assert "preset" not in cfg
    assert cfg["angles"] == {"mu": 0.0, "eta": 0.0, "chi": 90.0}
    assert cfg["fixed"]["chi"] and not cfg["fixed"]["phi"] and cfg["fixed"]["energy"]
    assert cfg["filters"]["delta"] == ["10", "120"]
    # the orientation lines are written at chi = 90, where the phi axis is vertical
    assert cfg["sample"]["mount"] == "0 0 90 0"
    assert np.allclose(_app_ub(cfg["sample"]), c._ub(), atol=1e-9)


def test_app_linked_and_nothing_to_write(rs):
    c = _si(rs)
    app = ra.open_app(c, hkl=(1, 1, 1))
    assert np.allclose(app.sample.UB, c._ub(), atol=1e-9)
    assert app.host.changes(app.write_state()) == []
    app.host_write.click()
    assert app.host_confirm.disabled


def test_lattice_edit_written_after_confirm(rs):
    c = _si(rs)
    U = np.asarray(c.u_matrix())
    app = ra.open_app(c, hkl=(1, 1, 1))
    for k in ("uc_a", "uc_b", "uc_c"):          # still cubic: the same orientations give the same U
        app.ctrl[k].value = 5.5
    app.ctrl["space_group"].value = "Fd-3m"
    app.host_write.click()
    assert "lattice: a 5.431 -&gt; 5.5, b 5.431 -&gt; 5.5" in app.host_changes.value
    assert "U (orientation)" not in app.host_changes.value
    assert c.unit_cell()["a"] == 5.431            # not before confirm
    _quiet(app.host_confirm.click)
    assert c.unit_cell()["c"] == 5.5 and c.unit_cell()["space_group"] == sgn("Fd-3m")
    assert np.allclose(c.u_matrix(), U)             # U kept, UB follows the lattice
    assert np.allclose(c._ub(), app.sample.UB, atol=1e-9)
    assert app.host.changes(app.write_state()) == []


def test_orientation_edit_replaces_u(rs):
    c = _si(rs)
    _set(rs, mu=0, eta=0, chi=90)
    app = ra.open_app(c, hkl=(1, 1, 1))
    app.ctrl["orientations"].value = "(0,0,1) > up\n(1,0,0) > beam"
    app.host_write.click()
    assert "U (orientation)" in app.host_changes.value and "0 0 90 0" in app.host_changes.value
    _quiet(app.host_confirm.click)
    assert np.allclose(c._ub(), app.sample.UB, atol=1e-9)
    tags = [o.get("tag") for o in c.orientations()]
    assert tags[-2:] == list(ra.APP_TAGS) and "n" in tags        # the earlier ones stay
    pos = c.orientations()[-1]["position"]
    assert rc.position_to_angles(pos)["chi"] == 90.0
    # written twice: the app's orientations are replaced, not added again
    app.ctrl["orientations"].value = "(0,0,1) > up\n(0,1,0) > beam"
    app.host_write.click()
    _quiet(app.host_confirm.click)
    assert [o.get("tag") for o in c.orientations()].count("app 1") == 1


def test_constraints_written_only_when_asked(rs):
    c = _si(rs)
    app = ra.open_app(c, hkl=(1, 1, 1))          # "sd" setup: mu, eta, chi held at 0
    app.host_write.click()
    assert app.host_confirm.disabled                 # the setup alone is not a change of the crystal
    app.host_with_constraints.value = True
    assert "constraints:" in app.host_changes.value and not app.host_confirm.disabled
    _quiet(app.host_confirm.click)
    held = {k: v for k, v in c.constraints._base_dict().items() if v is not None and k != "h2_detector"}
    assert held == {"mu": 0.0, "eta": 0.0, "chi": 0.0}
    assert c._solution_ranges() == {"gamma": [-150.0, 10.0], "delta": [-10.0, 120.0]}


def test_current_state(rs):
    c = _si(rs)
    d = rs.diffractometer
    d.eta.set_target_value(12.5).wait()
    app = ra.open_app(c, hkl=(1, 1, 1), energy=8000)
    assert app.energy() == 8000
    app.host_now.click()
    assert app.energy() == ENERGY and app.ctrl["eta"].value == 12.5


def test_cif_kept_through_lattice_edits_and_to_the_app(rs):
    c = rs.create_crystal("sto", unit_cell=dict(a=1, b=1, c=1, alpha=90, beta=90, gamma=90))
    st = _quiet(c.load_cif, STO_CIF)
    assert c.unit_cell()["a"] == 3.905 and c.unit_cell()["space_group"] == sgn("Pm-3m")
    assert len(st.sites) == 3
    c.add_orientation([0, 0, 1], "up")
    c.add_orientation([1, 0, 0], "beam")
    _quiet(c.calc_ub)
    _quiet(c.set_unit_cell, "sto", 3.91, 3.91, 3.91, 90, 90, 90)
    assert c.unit_cell()["structure"]["name"] == st.name
    app = ra.open_app(c)
    assert app.structure is not None and app.ctrl["uc_a"].value == 3.91
    assert app.host.changes(app.write_state()) == []


def test_new_ub_from_cif(rs, monkeypatch, tmp_path):
    path = tmp_path / "sto.cif"
    path.write_text(STO_CIF)
    answers = iter(["", str(path)] + [""] * 8)
    monkeypatch.setattr("builtins.input", lambda p="": next(answers))
    c = _quiet(rs.create_crystal, "sto2")
    assert c.unit_cell()["a"] == 3.905 and c.unit_cell()["space_group"] == sgn("Pm-3m")
    assert len(c.orientations()) == 2 and len(c.u_matrix())


def test_installed_detector_and_default_setup():
    class Cfg:
        def __init__(self, **flags):
            self.flags = flags

        def jfs(self):
            return [("JF01T03V01", "det_diff")]

        def __getattr__(self, name):
            if name == "flags":
                raise AttributeError(name)
            return lambda: self.flags.get(name, False)

    class Diff:
        configuration = Cfg(thc=True)

    assert ra.installed_detector(Diff()).startswith("JF01T03 ") and "turned" not in ra.installed_detector(Diff())
    assert ra.default_setup(Diff()) == "thc"
    Diff.configuration = Cfg(gic=True)
    assert ra.default_setup(Diff()) == "gic"
    Diff.configuration = ["robot"]
    assert ra.default_setup(Diff()) == "sd" and ra.installed_detector(Diff()) is None


def test_lattice_edit_that_changes_u(rs):
    """a != b: the same orientation lines give another U; the app's is written."""
    c = _si(rs)
    app = ra.open_app(c, hkl=(1, 1, 1))
    app.ctrl["uc_a"].value = 5.5
    app.host_write.click()
    assert "U (orientation)" in app.host_changes.value
    _quiet(app.host_confirm.click)
    assert np.allclose(c._ub(), app.sample.UB, atol=1e-9)
